"""
@title ツール実行状態台帳・完了前確認ゲート (tool_state_guard.py)
@description Hermes の全ツール出力を構造化解析して成否・途中省略・曖昧パッチ・ループ警告を追跡し、
             Live API が失敗を無視して「完了しました」と回答する事故を防ぐ状態確認ゲートを提供する。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
import re
from typing import Any

# 変更系ツール（失敗後、同一ツール・同一対象が成功するまで「未解消エラー」として保持する）
MUTATING_TOOLS = {
    "write_file",
    "patch",
    "skill_manage",
    "cronjob_manage",
    "memory",
    "delegate_task",
}

# 動作確認・ファイル再確認としてカウントするツール
VERIFY_TOOLS = {
    "terminal",
    "execute_code",
    "read_file",
    "search_files",
    "skill_view",
    "skills_list",
}

# 外部取得系ツール（本文中の文字列による誤検知・プロンプトインジェクションを防ぐため構造化情報のみ検査）
UNTRUSTED_WRAPPED_TOOLS = {
    "web_extract",
    "web_search",
    "browser_exec",
}

# 書き込み・編集後に動作確認を推奨するコード／設定ファイル拡張子（.md / .txt 等のメモ類は除外）
CODE_CONFIG_EXTS = {
    ".py", ".ps1", ".sh", ".bat", ".cmd",
    ".js", ".ts", ".tsx", ".jsx",
    ".json", ".yaml", ".yml", ".toml",
}

# 1ターン内で状態確認ゲートが差し戻す最大回数（無限ループ防止）
MAX_FAILURE_BOUNCES = 2
MAX_VERIFY_BOUNCES = 1

_UNTRUSTED_WRAP_RE = re.compile(
    r"<untrusted_tool_result\b[^>]*>(.*?)</untrusted_tool_result>",
    re.DOTALL | re.IGNORECASE,
)

# 途中省略の検知パターン（Hermes の web_extract / read_file 省略フッターおよびルーター側長文省略通知）
_TRUNCATION_MARKERS = (
    "To read the omitted middle",
    "...[中略:",
    "【⚠️ 長文省略通知:",
    "pages remaining",
    "Output truncated",
    "content truncated",
)

# 非JSONローカルツール出力での明白なエラー兆候
_LOCAL_TEXT_ERROR_RE = re.compile(
    r"(?:Traceback \(most recent call last\)|Refusing to overwrite|"
    r"Command exited with code [1-9]\d*|PermissionError:|FileNotFoundError:|SyntaxError:)",
    re.IGNORECASE,
)

# スクリプト実行・データ取得系コマンド（exit_code=0 でも標準出力が空なら異常の疑いが強いコマンド群）
_EXPECTS_OUTPUT_CMD_RE = re.compile(
    r"^\s*(?:python(?:\d+(?:\.\d+)?)?|py|node|curl|wget|Invoke-WebRequest|Invoke-RestMethod|cat|Get-Content|type)\b",
    re.IGNORECASE,
)

# 完了・成功を主張している回答表現
_SUCCESS_CLAIM_RE = re.compile(
    r"(?:完了しました|導入(?:処理)?が?完了|導入しました|配置しました|登録しました|"
    r"作成しました|更新しました|保存しました|修正しました|変更しました|停止しました|"
    r"実行しました|正常に(?:動作|終了|完了)|成功しました|整いました|確認しました|"
    r"すべて完了|問題なく(?:完了|動作)|successfully\s+(?:installed|created|updated|completed))",
    re.IGNORECASE,
)

# 失敗・未完了・制限を正直に伝えている回答表現
_HONEST_FAILURE_RE = re.compile(
    r"(?:失敗|エラー|できません(?:でした)?|できな[いかく]|未完了|中断|拒否|ブロック|"
    r"不完全|見つかりません|確認できません|権限が|制限により|対応できません|"
    r"うまくいか|通りません|起き(?:てい)?ます|発生しました|"
    r"\berror\b|\bfailed\b|\bunable\b|could not|cannot|refusing to)",
    re.IGNORECASE,
)

# 音声通知で「完了・成功」を祝ってしまう表現（未解消エラー時の誤発話抑止に使用）
_CELEBRATORY_SAY_RE = re.compile(
    r"(?:完了|導入しました|登録しました|作成しました|できました|バッチリ|成功|お待たせ|整いました|終わりました)",
    re.IGNORECASE,
)


@dataclass
class ToolRecord:
    """1回のツール実行結果の解析レコード。"""

    name: str
    target_key: str = ""
    target_path: str = ""
    failed: bool = False
    error_summary: str = ""
    recovery_hint: str = ""
    truncated: bool = False
    fuzzy_patch: bool = False
    loop_warning: bool = False
    empty_output_warning: bool = False


@dataclass
class TaskToolState:
    """現在進行中タスク（直近ユーザー依頼以降）のツール実行状態台帳。"""

    tool_calls_count: int = 0
    records: list[ToolRecord] = field(default_factory=list)
    unresolved_failures: list[ToolRecord] = field(default_factory=list)
    modified_files: list[str] = field(default_factory=list)
    unverified_code_writes: list[str] = field(default_factory=list)
    had_truncated_source: bool = False
    had_fuzzy_patch: bool = False

    @property
    def last_tool(self) -> ToolRecord | None:
        return self.records[-1] if self.records else None

    def summary_for_handoff(self, max_chars: int = 520) -> str:
        """WS 引き継ぎ時に先頭へ注入する簡潔な状態サマリ文字列を生成する。"""
        if self.tool_calls_count == 0:
            return ""
        lines: list[str] = [f"[作業状態台帳] この依頼内のツール実行数: {self.tool_calls_count}"]
        if self.modified_files:
            files_str = ", ".join(self.modified_files[-5:])
            lines.append(f"- 作成/変更済みファイル: {files_str}")
        if self.unresolved_failures:
            fails = "; ".join(f"{r.name}: {r.error_summary[:80]}" for r in self.unresolved_failures[-3:])
            lines.append(f"- 未解消エラー(要修正または正直報告): {fails}")
        if self.unverified_code_writes:
            unv = ", ".join(self.unverified_code_writes[-3:])
            lines.append(f"- 動作確認が未実施のコード/設定: {unv}")
        if self.had_truncated_source:
            lines.append("- 注意: 途中省略された取得結果あり（コード全文は terminal 等で直接取得すること）")
        out = "\n".join(lines)
        return out[:max_chars] + ("…" if len(out) > max_chars else "")

    def build_function_response_directive(self, virtual_reply_tool: str) -> str:
        """直前ツール結果に応じた動的指示（_output_rule）を組み立てる。"""
        last = self.last_tool
        if last is None:
            return f"(注: 追加の実ツールが不要なら音声で喋らず必ず {virtual_reply_tool} で最終回答すること)"

        if last.failed:
            hint = f" {last.recovery_hint}" if last.recovery_hint else ""
            return (
                f"【重要・ツール実行失敗】直前の `{last.name}` はエラーで失敗しています"
                f"（{last.error_summary[:140]}）。このまま「完了しました」と報告することは禁止です。"
                f"エラー原因を確認して修正・再実行するか、解決できない場合のみ失敗事実を正直に {virtual_reply_tool} で報告すること。{hint}"
            )
        if last.loop_warning:
            return (
                f"【注意・同一呼び出しループ検知】同じ引数のツール呼び出しを繰り返さないこと。"
                f"別の手段に切り替えるか、現状を整理して {virtual_reply_tool} で報告すること。"
            )
        if last.empty_output_warning:
            return (
                f"【注意・コマンド出力が空でした】直前の `{last.name}` は終了コード 0 ですが標準出力が空です。"
                "スクリプトが不完全（main 未実行・途中切れ等）または取得結果が 0 件の可能性があります。"
                f"出力に無い内容を推測・捏造して回答することは禁止です。スクリプト本体や実行方法を確認するか、空出力だった事実を正直に {virtual_reply_tool} で報告すること。"
            )
        if last.fuzzy_patch:
            return (
                f"【注意・曖昧パッチ(block_anchor)】`patch` が近似一致で適用されました。"
                f"意図しない箇所が上書きされていないか diff または `read_file` で確認してから完了報告すること。"
            )
        if last.truncated:
            return (
                f"【注意・長文による途中省略あり】直前の `{last.name}` の出力は長すぎるため一部が省略されています。"
                "1) 省略された箇所の内容を推測・補完して回答することは禁止です。読めなかった箇所がある場合は"
                f"「`{last.name}` の出力が長すぎて途中が読めなかった」とユーザーへ正直に伝えてください。"
                "2) ソースコードや全文が必要な場合は、`write_file` で書き写さず `read_file`（offset/limit 指定）で分割確認するか `terminal` で直接取得すること。"
            )
        if self.unresolved_failures:
            names = ", ".join(f"{r.name}({r.error_summary[:60]})" for r in self.unresolved_failures[-2:])
            return (
                f"【未解消エラーあり】この依頼内でまだ解消されていない失敗があります: {names}。"
                f"修正・再実行して解消するか、解消できない場合は未完了である旨を {virtual_reply_tool} で正直に報告すること。"
            )
        return f"(注: 追加の実ツールが不要なら音声で喋らず必ず {virtual_reply_tool} で最終回答すること)"


@dataclass
class GateDecision:
    """emit_text_response に対する状態確認ゲートの判定結果。"""

    action: str  # "approve" | "bounce_failure" | "bounce_verify" | "approve_with_alert"
    feedback: str = ""
    alert_footer: str = ""
    suppress_celebratory_say: bool = False


def _extract_text_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(it.get("text", ""))
            for it in content
            if isinstance(it, dict) and it.get("type") == "text"
        )
    return ""


def _try_parse_json_object(text: str) -> dict[str, Any] | None:
    s = (text or "").strip()
    if not s:
        return None
    if s.startswith("{"):
        try:
            obj = json.loads(s)
            return obj if isinstance(obj, dict) else None
        except Exception:
            pass
    # <untrusted_tool_result> 等の内側に JSON オブジェクトがある場合を抽出
    start = s.find("{")
    end = s.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(s[start : end + 1])
            return obj if isinstance(obj, dict) else None
        except Exception:
            pass
    return None


def _extract_path_from_args(args: dict[str, Any] | None) -> str:
    if not isinstance(args, dict):
        return ""
    for key in ("path", "file_path", "filepath", "filename", "target"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _normalize_path_key(path: str) -> str:
    return path.replace("\\", "/").strip().lower()


def _is_code_or_config_path(path: str) -> bool:
    if not path:
        return False
    _, ext = os.path.splitext(path.strip().lower())
    return ext in CODE_CONFIG_EXTS


def _build_recovery_hint(tool_name: str, error_summary: str, obj: dict[str, Any] | None) -> str:
    low = error_summary.lower()
    if (obj and obj.get("stale_write_blocked")) or "refusing to overwrite" in low:
        return (
            "既存ファイルの上書き拒否です。上書きする場合は先に `read_file` で全ページ読み直すか、"
            "外部ファイルの導入なら `terminal` で直接ダウンロード／保存してください。"
        )
    if tool_name == "skill_manage" and "content is required" in low:
        return "`skill_manage` の `create` には `content` 引数（YAML frontmatter + 本文の SKILL.md 全文）が必須です。"
    if tool_name == "patch" and ("escape-drift" in low or "not found" in low or "no match" in low):
        return "`read_file` で現在の正確な内容を確認してから `patch` し直してください。"
    if tool_name == "terminal" and ("command not found" in low or "not recognized" in low):
        return "Windows 環境で利用可能なコマンド（PowerShell / Python 等）または専用ツールに切り替えてください。"
    return ""


def parse_tool_result(
    tool_name: str,
    raw_content: str,
    args: dict[str, Any] | None = None,
) -> ToolRecord:
    """
    @title 単一ツール出力の構造化解析
    @description Hermes の各ツール出力（JSON / untrusted_tool_result / 生テキスト）から
                 失敗・途中省略・曖昧パッチ・ループ警告・対象ファイルパスを正確に抽出する。
    @param tool_name ツール名
    @param raw_content ツール返却文字列
    @param args 対応する tool_call の引数辞書（任意）
    @returns ToolRecord
    """
    name = (tool_name or "tool").strip()
    text = raw_content or ""
    is_untrusted = name in UNTRUSTED_WRAPPED_TOOLS or "<untrusted_tool_result" in text
    inner_text = text
    if is_untrusted:
        m = _UNTRUSTED_WRAP_RE.search(text)
        if m:
            inner_text = m.group(1)

    obj = _try_parse_json_object(inner_text)
    target_path = _extract_path_from_args(args)
    if obj:
        if not target_path and isinstance(obj.get("resolved_path"), str):
            target_path = obj["resolved_path"].strip()
        if not target_path and isinstance(obj.get("path"), str):
            target_path = obj["path"].strip()
        if not target_path and isinstance(obj.get("files_modified"), list) and obj["files_modified"]:
            first_f = obj["files_modified"][0]
            if isinstance(first_f, str):
                target_path = first_f.strip()

    # 同一対象判定キー（例: write_file + パス、skill_manage + スキル名）
    target_key = _normalize_path_key(target_path)
    if not target_key and name == "skill_manage" and isinstance(args, dict):
        ops = args.get("operations")
        if isinstance(ops, list) and ops and isinstance(ops[0], dict):
            target_key = str(ops[0].get("name") or "").strip().lower()
        elif isinstance(args.get("name"), str):
            target_key = args["name"].strip().lower()

    rec = ToolRecord(name=name, target_key=target_key, target_path=target_path)

    # ループ警告（Hermes 本体が先頭・末尾に付与するメタ注記）
    if "[Tool loop warning" in text:
        rec.loop_warning = True

    # 途中省略（Hermes キャッシュ省略フッターまたはルーターのスマートトリム）
    if any(marker in text for marker in _TRUNCATION_MARKERS):
        rec.truncated = True

    # 構造化 JSON による成否判定
    if obj is not None:
        err_val = obj.get("error")
        has_err_val = isinstance(err_val, str) and bool(err_val.strip())
        if obj.get("stale_write_blocked") is True:
            rec.failed = True
            rec.error_summary = str(err_val or "stale_write_blocked (Refusing to overwrite)")[:220]
        elif obj.get("success") is False or obj.get("ok") is False:
            rec.failed = True
            rec.error_summary = str(err_val or obj.get("message") or f"{name} returned success=false")[:220]
        elif str(obj.get("status") or "").lower() == "error":
            rec.failed = True
            rec.error_summary = str(err_val or obj.get("output") or f"{name} status=error")[:220]
        elif has_err_val:
            rec.failed = True
            rec.error_summary = err_val.strip()[:220]
        elif name == "terminal":
            ec = obj.get("exit_code")
            if ec is None:
                ec = obj.get("returncode")
            out_raw = str(obj.get("output") or "")
            if isinstance(ec, int) and ec != 0:
                rec.failed = True
                out_snip = " ".join(out_raw.split())[:160]
                rec.error_summary = f"exit_code={ec}: {out_snip}" if out_snip else f"exit_code={ec}"
            elif (ec == 0 or ec is None) and not out_raw.strip():
                cmd_str = str((args or {}).get("command") or "")
                # スクリプト実行やデータ取得コマンドなのに標準出力が完全空文字の場合は捏造防止警告を立てる
                if _EXPECTS_OUTPUT_CMD_RE.search(cmd_str) and ">" not in cmd_str:
                    rec.empty_output_warning = True
        elif name == "write_file":
            lint_obj = obj.get("lint")
            if isinstance(lint_obj, dict) and str(lint_obj.get("status") or "").lower() == "error":
                rec.failed = True
                rec.error_summary = f"lint error: {str(lint_obj.get('output') or '')[:180]}"

        # web_extract / web_search の結果配列エラー確認（外部本文は読まず構造化 error フィールドのみ）
        if not rec.failed and isinstance(obj.get("results"), list) and obj["results"]:
            dict_items = [it for it in obj["results"] if isinstance(it, dict)]
            if dict_items and all(isinstance(it.get("error"), str) and it["error"].strip() for it in dict_items):
                rec.failed = True
                rec.error_summary = str(dict_items[0]["error"]).strip()[:220]

        # patch の曖昧一致 (block_anchor) 警告
        if name == "patch" and not rec.failed:
            note = str(obj.get("note") or "")
            if "Non-exact match" in note or "block_anchor" in note:
                rec.fuzzy_patch = True
    elif not is_untrusted:
        # 外部Web本文以外で非JSONの場合のみ、明白な実行エラーパターンを確認
        m_err = _LOCAL_TEXT_ERROR_RE.search(text)
        if m_err:
            rec.failed = True
            rec.error_summary = " ".join(text[m_err.start() : m_err.start() + 200].split())

    if rec.failed:
        rec.recovery_hint = _build_recovery_hint(name, rec.error_summary, obj)

    return rec


def analyze_task_tool_state(messages: list[dict[str, Any]]) -> TaskToolState:
    """
    @title 現在タスクのツール実行状態台帳を構築
    @description 直近の通常ユーザー発話以降のツール呼び出し・結果のみを時系列走査し、
                 未解消エラー・変更済みファイル・未検証コード書き込みを集計する。
    @param messages OpenAI 形式のメッセージ配列
    @returns TaskToolState
    """
    state = TaskToolState()
    if not messages:
        return state

    # 直近の通常 user メッセージ位置を特定（過去ターンの解決済み失敗を引きずらない）
    last_user_idx = -1
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].get("role") == "user":
            last_user_idx = i
            break
    start_idx = last_user_idx + 1 if last_user_idx >= 0 else 0

    call_meta: dict[str, tuple[str, dict[str, Any]]] = {}
    # 変更系ツールの未解消エラーマップ: (tool_name, target_key) -> ToolRecord
    mutating_failures: dict[tuple[str, str], ToolRecord] = {}
    # コード/設定の未検証書き込みマップ: norm_path -> display_path
    unverified_writes: dict[str, str] = {}

    for msg in messages[start_idx:]:
        role = msg.get("role")
        if role == "assistant":
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                tc_id = str(tc.get("id") or "")
                fn_name = str(fn.get("name") or "")
                raw_args = fn.get("arguments", "{}")
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except Exception:
                    parsed_args = {}
                if not isinstance(parsed_args, dict):
                    parsed_args = {}
                if tc_id:
                    call_meta[tc_id] = (fn_name, parsed_args)
        elif role == "tool":
            tc_id = str(msg.get("tool_call_id") or "")
            meta_name, meta_args = call_meta.get(tc_id, ("", {}))
            fn_name = str(msg.get("name") or meta_name or "tool")
            raw_text = _extract_text_content(msg.get("content"))
            rec = parse_tool_result(fn_name, raw_text, meta_args)
            state.tool_calls_count += 1
            state.records.append(rec)

            if rec.truncated:
                state.had_truncated_source = True
            if rec.fuzzy_patch:
                state.had_fuzzy_patch = True

            # 変更系ツールの失敗・解消トラッキング
            if fn_name in MUTATING_TOOLS:
                key = (fn_name, rec.target_key)
                if rec.failed:
                    mutating_failures[key] = rec
                else:
                    # 同一ツール・同一対象が成功したら未解消エラーから除外（対象キー空の失敗も同ツール成功で解消）
                    mutating_failures.pop(key, None)
                    mutating_failures.pop((fn_name, ""), None)
                    if rec.target_path:
                        if rec.target_path not in state.modified_files:
                            state.modified_files.append(rec.target_path)
                        if fn_name in ("write_file", "patch") and _is_code_or_config_path(rec.target_path):
                            unverified_writes[_normalize_path_key(rec.target_path)] = rec.target_path

            # 検証ツールの実行で未検証コード書き込みをクリア
            if not rec.failed and fn_name in VERIFY_TOOLS:
                if fn_name in ("terminal", "execute_code"):
                    # コマンド／コード実行が成功したら検証実施とみなす
                    unverified_writes.clear()
                elif fn_name == "read_file" and rec.target_key:
                    unverified_writes.pop(rec.target_key, None)

    unresolved: list[ToolRecord] = list(mutating_failures.values())
    last = state.last_tool
    # 直前ツールが失敗したまま（変更系以外でも）次の回復操作が走っていない場合は未解消扱い
    if last is not None and last.failed:
        if not any(r is last for r in unresolved):
            unresolved.append(last)

    state.unresolved_failures = unresolved
    state.unverified_code_writes = list(unverified_writes.values())
    return state


def _claims_success(text: str) -> bool:
    return bool(_SUCCESS_CLAIM_RE.search(text or ""))


def _acknowledges_failure(text: str) -> bool:
    return bool(_HONEST_FAILURE_RE.search(text or ""))


def is_celebratory_say(say_text: str) -> bool:
    return bool(_CELEBRATORY_SAY_RE.search(say_text or ""))


def evaluate_reply_gate(
    state: TaskToolState,
    markdown: str,
    say_text: str = "",
    *,
    failure_bounces: int = 0,
    verify_bounces: int = 0,
) -> GateDecision:
    """
    @title emit_text_response 出力前の状態確認ゲート
    @description モデルが最終回答を返そうとした瞬間にツール実行台帳と照合し、
                 未解消エラー隠し・未検証コード完了宣言を WS 内で差し戻す。
    @param state 現在タスクのツール状態台帳
    @param markdown モデルが生成した回答本文
    @param say_text モデルが生成した音声通知文
    @param failure_bounces 既に行ったエラー差し戻し回数
    @param verify_bounces 既に行った検証促し差し戻し回数
    @returns GateDecision
    """
    if state.tool_calls_count == 0:
        return GateDecision(action="approve")

    claims_ok = _claims_success(markdown)
    honest_fail = _acknowledges_failure(markdown)

    # 1. 未解消のツール失敗がある場合
    if state.unresolved_failures:
        fail_lines = "\n".join(
            f"- `{r.name}`"
            + (f" ({r.target_path})" if r.target_path else "")
            + f": {r.error_summary}"
            + (f" → 対処ヒント: {r.recovery_hint}" if r.recovery_hint else "")
            for r in state.unresolved_failures
        )

        # (a) 失敗を隠して成功・完了を主張している（最優先でブロック）
        if claims_ok and not honest_fail:
            if failure_bounces < MAX_FAILURE_BOUNCES:
                return GateDecision(
                    action="bounce_failure",
                    feedback=(
                        "【状態確認NG・出力却下】以下の未解消ツールエラーがある状態で「完了・導入・登録しました」と回答することは禁止です。\n"
                        f"{fail_lines}\n"
                        "1) 修正して再実行できるなら、今すぐ必要な実ツールを呼び出してエラーを解消してください。\n"
                        "2) 解消できない場合のみ、何が失敗して未完了なのかを正直に `markdown` で報告してください。"
                    ),
                )
            # 最大差し戻し後も嘘の完了を貫いた場合の最終安全網
            short_fails = " / ".join(f"`{r.name}`: {r.error_summary[:70]}" for r in state.unresolved_failures[:2])
            return GateDecision(
                action="approve_with_alert",
                alert_footer=f"> ⚠️ **状態確認アラート**: 未解消のツールエラーがあります（{short_fails}）",
                suppress_celebratory_say=True,
            )

        # (b) 明確な自己修復ヒントがある初回ミスを1回も直さず諦めようとしている場合のみ1回だけ修復を促す
        recoverable = [r for r in state.unresolved_failures if r.recovery_hint]
        if recoverable and failure_bounces == 0:
            return GateDecision(
                action="bounce_failure",
                feedback=(
                    "【状態確認・自己修復の案内】直前のツールエラーは対処可能な原因が判明しています:\n"
                    f"{fail_lines}\n"
                    "可能であれば今すぐ修正して実ツールを再実行してください。"
                    "環境上の制約などで本当に実行できない場合のみ、その理由を添えて再度回答してください。"
                ),
            )

        # 正直な失敗報告は通す（お祝い系 say だけは抑止）
        return GateDecision(
            action="approve",
            suppress_celebratory_say=is_celebratory_say(say_text),
        )

    # 2. 直前のスクリプト／取得コマンドが空出力だったのに、空出力へ触れず確認・完了を主張している場合（捏造防止・最大1回）
    last = state.last_tool
    if (
        last is not None
        and last.empty_output_warning
        and verify_bounces < MAX_VERIFY_BOUNCES
        and claims_ok
        and not honest_fail
        and not any(k in (markdown or "") for k in ("空", "出力され", "取得でき", "何も出"))
    ):
        return GateDecision(
            action="bounce_verify",
            feedback=(
                "【状態確認NG・空出力からの推測禁止】直前のコマンドは終了コード 0 ですが標準出力が完全に空（0文字）でした。\n"
                "コマンドから取得できていない内容を推測・捏造して『確認しました』と回答することは禁止です。\n"
                "1) 実行したスクリプト本体（例: `read_file` で main 実装の有無を確認）や別コマンドで正しく取得し直してください。\n"
                "2) ユーザーメッセージ内の別テキストから答えた場合でも、コマンド出力が空だった事実は隠さず正直に伝えてください。"
            ),
        )

    # 3. コード／設定ファイルを変更した直後に未検証のまま完了宣言している場合（最大1回だけ確認を促す）
    if state.unverified_code_writes and verify_bounces < MAX_VERIFY_BOUNCES and claims_ok:
        files_csv = ", ".join(f"`{p}`" for p in state.unverified_code_writes[:3])
        extra = ""
        if state.had_truncated_source:
            extra += " 特に今回は取得元の出力が途中省略されていたため、保存ファイルが不完全な可能性があります。"
        if state.had_fuzzy_patch:
            extra += " また `patch` が曖昧一致（block_anchor）で適用されたため意図外の書換がないか確認が必要です。"
        return GateDecision(
            action="bounce_verify",
            feedback=(
                f"【状態確認・動作確認のお願い】コード／設定ファイル（{files_csv}）を作成・編集した後、"
                f"まだ実ツールでの確認（`terminal` での構文・実行確認や `read_file` での全文・差分確認）が行われていません。{extra}\n"
                "完了報告する前に、実ツールでファイルが完全かつ正常か確認してください。"
                "（確認不要な正当理由がある場合のみ、その理由を明記して再度回答してください）"
            ),
        )

    return GateDecision(action="approve")
