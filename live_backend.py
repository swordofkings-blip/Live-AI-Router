"""
@title Stage 4a: Gemini Live API バックエンド (live_backend.py)
@description 既存の gemini-live-proxy で実証済みの Live API 制御
             （仮想 emit_text_response / ツール前仮想 think / <think> 分離 /
               WebSocket 再利用＋相槌フレーム排出 / 8分再接続時の履歴圧縮 / 4段フォールバック）
             を独立モジュールとして提供する。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import unicodedata
import uuid
from typing import Any, AsyncIterator, Callable

import websockets

from tool_state_guard import (
    MAX_FAILURE_BOUNCES,
    TaskToolState,
    analyze_task_tool_state,
    evaluate_reply_gate,
)

GEMINI_WS_BASE = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)

VIRTUAL_REPLY_TOOL = "emit_text_response"
VIRTUAL_THINK_TOOL = "think"
MAX_THINK_STEPS_PER_TURN = 2  # 1ターン内で think を連続許可する上限（無限ループ防止）
# ツール説明の上限文字数（0以下で切り詰め無効。多機能ツールの注意書きを全文渡すため既定は切り詰めなし）
MAX_TOOL_DESC_CHARS = 0
MAX_PARAM_DESC_CHARS = 0
MAX_RECONNECT_TURNS = 16  # 通常再接続時に引き継ぐ最大ターン数
MAX_OLD_PART_CHARS = 1200  # 通常再接続時に「過去タスク」の古い本文・ツール結果を先頭末尾保持で圧縮する上限文字数
MAX_TOOL_RESULT_CHARS = 16000  # 1回の巨大ツール結果で Live WS が詰まるのを防ぐ上限文字数（中規模コード全文を収めるため 16K）
MAX_WS_TOOL_TURNS = 5  # 同一 Live WS で連続処理するツールターン上限（超過前に新鮮セッションへ予防引き継ぎ）
MAX_WS_CUMULATIVE_CHARS = 48000  # 同一 Live WS 再利用中の追加送信累計文字数上限（tool_turns>=2 以降で超過時に予防引き継ぎ）
RECOVERY_RECONNECT_TURNS = 8  # 途中切れリカバリ再接続時に引き継ぐ最大ターン数（強圧縮）
RECOVERY_OLD_PART_CHARS = 600  # 途中切れリカバリ再接続時の過去パート圧縮上限文字数

VIRTUAL_REPLY_INSTRUCTION = (
    "[CRITICAL OUTPUT RULE] 複雑な依頼やツール選択では、実ツールを呼ぶ前にまず "
    f"{VIRTUAL_THINK_TOOL} ツールで短く計画を整理してから必要な実ツールを呼び出すこと。"
    f"ユーザーへ最終テキスト回答を返す時は、絶対に音声で読み上げず、必ず先頭の {VIRTUAL_REPLY_TOOL} ツールを呼び出して "
    "各引数（thought / markdown / say）を役割通りに分離して出力すること。"
    "markdown 引数にはユーザーへ見せる純粋な日本語Markdown本文のみを書き、思考メモや <think>/<say> タグは一切含めないこと。"
)

TPM_WAIT_NOTICE = (
    "今、上位の Gemini モデルの利用上限（TPM）がいっぱいいっぱいになっているみたいです…！\n"
    "1分ほど待つと自動で復活するので、少しおいてからもう一度話しかけてくださいね。"
)
_QUOTA_ERR_KEYWORDS = (
    "429", "quota", "exhausted", "rate", "limit",
    "1011", "1008", "overloaded", "unavailable", "too many",
)
_THINK_TAG_RE = re.compile(r"<think>(.*?)</think>\s*", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"(```[\s\S]*?```)", re.MULTILINE)
_ANY_SAY_TAG_RE = re.compile(
    r'\s*<say(?:\s+voice=["\']?[a-zA-Z0-9_-]+["\']?)?\s*>((?:(?!</?say\b).)*?)</say>\s*',
    re.DOTALL | re.IGNORECASE,
)
_ORPHAN_SAY_TAG_RE = re.compile(r"</?say(?:\s+[^>]*)?>", re.IGNORECASE)
_TRAILING_VOICE_QUOTE_RE = re.compile(r"(?:\s*\n+\s*>\s*🔊[^\n]*)+$", re.MULTILINE)
_LEAKED_PROMPT_ECHO_RE = re.compile(
    r"^(?:を記述する。\s*)?(?:\s*[-・*]\s*末尾に完了を知らせる短いひとこと[^。\n]*?(?:<say>.*?</say>)?[^。\n]*?(?:で添える。?|添えること。?)\s*)+",
    re.DOTALL,
)
_LEAKED_THINK_MARKERS = (
    "事実と推測の切り分け",
    "ステップごとの論理検証",
    "反例や注意点の確認",
    "前提整理:",
    "前提整理：",
    "<think>",
    "</think>",
)
_CLEAN_SENTENCE_ENDINGS = set("。！？!?.」』)）】]`>…~〜♪")
_TRUNCATED_TAIL_CHARS = set("、,（(「『【[・：:はがをにでとものへや")


def _redact_api_key(text: str, api_key: str = "") -> str:
    """ログ・例外文字列から API キーおよび key=... クエリをマスクする。"""
    out = re.sub(r"(key=)[^&\s\"']+", r"\1***", str(text))
    if api_key:
        out = out.replace(api_key, "***")
    return out


def _is_corrupted_audio_fallback(text: str) -> bool:
    """
    @title 音声フォールバック出力の破損・思考漏れ判定
    @description emit_text_response を経由せず outputTranscription に落ちた文が
                 思考メモの漏れや明らかな途中切れかどうかを判定する。
    @param text バッファリングされた outputTranscription / text 結合文字列
    @returns 異常（リトライ対象）なら True、正常に完結していれば False
    """
    s = (text or "").strip()
    if not s:
        return True
    if any(m in s for m in _LEAKED_THINK_MARKERS):
        return True
    # 未閉鎖のコードブロック
    if s.count("```") % 2 == 1:
        return True
    if len(s) >= 12:
        last = s[-1]
        # 英数字・URL・記号終端は正常とみなし、日本語の明らかな途中切れのみ検知する
        if last in _TRUNCATED_TAIL_CHARS:
            return True
        if (
            last not in _CLEAN_SENTENCE_ENDINGS
            and not last.isascii()
            and unicodedata.category(last)[0] not in ("P", "S")
        ):
            return True
    return False


def _trim_desc(text: str, limit: int) -> str:
    cleaned = " ".join(text.split()).strip()
    if limit <= 0 or len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit] + "…"


def _sanitize_schema(schema: Any) -> dict[str, Any]:
    if not isinstance(schema, dict):
        return {"type": "OBJECT", "properties": {}}
    raw_type = schema.get("type", "object")
    if isinstance(raw_type, list):
        non_null = [t for t in raw_type if t != "null"]
        raw_type = non_null[0] if non_null else "string"
    type_map = {
        "object": "OBJECT", "string": "STRING", "integer": "INTEGER",
        "number": "NUMBER", "boolean": "BOOLEAN", "array": "ARRAY",
    }
    out: dict[str, Any] = {"type": type_map.get(str(raw_type).lower(), "STRING")}
    if isinstance(schema.get("description"), str):
        out["description"] = _trim_desc(schema["description"], MAX_PARAM_DESC_CHARS)
    if isinstance(schema.get("enum"), list) and out["type"] == "STRING":
        out["enum"] = [str(x) for x in schema["enum"]]
    if out["type"] == "ARRAY":
        out["items"] = _sanitize_schema(schema.get("items", {"type": "string"}))
    if out["type"] == "OBJECT":
        props = schema.get("properties")
        out["properties"] = {k: _sanitize_schema(v) for k, v in props.items()} if isinstance(props, dict) else {}
        if isinstance(schema.get("required"), list):
            out["required"] = [r for r in schema["required"] if isinstance(r, str) and r in out["properties"]]
    return out


def _convert_tools(
    openai_tools: list[dict[str, Any]] | None,
    non_blocking: bool = False,
    enable_think_tool: bool = True,
    require_say: bool = False,
) -> list[dict[str, Any]]:
    decls: list[dict[str, Any]] = []
    for tool in openai_tools or []:
        if tool.get("type") != "function":
            continue
        fn = tool.get("function") or {}
        name = fn.get("name")
        if not name or name in (VIRTUAL_REPLY_TOOL, VIRTUAL_THINK_TOOL):
            continue
        decl: dict[str, Any] = {
            "name": name,
            "description": _trim_desc(str(fn.get("description") or ""), MAX_TOOL_DESC_CHARS),
        }
        if non_blocking:
            decl["behavior"] = "NON_BLOCKING"
        params = fn.get("parameters")
        if isinstance(params, dict) and params.get("properties"):
            decl["parameters"] = _sanitize_schema(params)
        decls.append(decl)

    think_decl: dict[str, Any] = {
        "name": VIRTUAL_THINK_TOOL,
        "description": "実ツール実行や最終回答の前に、計画・ツール選択・事実確認を整理するための非表示思考ツール。",
        "parameters": {
            "type": "OBJECT",
            "properties": {"note": {"type": "STRING", "description": "ユーザーには非表示の思考・計画メモ（日本語）"}},
            "required": ["note"],
        },
    }
    reply_props: dict[str, Any] = {
        "markdown": {
            "type": "STRING",
            "description": (
                "ユーザーに表示する純粋な日本語Markdown回答全文のみ。"
                "思考メモ・前提整理・手順の自己言及・<think>/<say>タグ・『> 🔊』行は絶対に混ぜないこと。"
            ),
        },
    }
    if enable_think_tool:
        reply_props = {
            "thought": {
                "type": "STRING",
                "description": (
                    "ユーザーには非表示の内部確認メモ（前提確認・ツール実行の成否検証）。"
                    "markdown には絶対に書かず、必ずこの thought 引数へ書くこと。"
                ),
            },
            **reply_props,
        }
    if require_say:
        reply_props["say"] = {
            "type": "STRING",
            "description": (
                "ユーザーへ声で知らせる短い1〜2文（英単語はカタカナ、絵文字可）。"
                "ツールが失敗・未完了のまま『完了しました』と言わないこと。発話不要なら空文字。"
            ),
        }
    reply_decl: dict[str, Any] = {
        "name": VIRTUAL_REPLY_TOOL,
        "description": "ユーザーへの最終テキスト回答を出力する。音声で喋らず、回答を構造化フィールドに分けて返す。",
        "parameters": {
            "type": "OBJECT",
            "properties": reply_props,
            "required": ["markdown"],
        },
    }
    if non_blocking:
        think_decl["behavior"] = "NON_BLOCKING"
        reply_decl["behavior"] = "NON_BLOCKING"
    if enable_think_tool:
        decls.insert(0, think_decl)
    decls.insert(0, reply_decl)
    return [{"functionDeclarations": decls}]


def _think_instruction(reasoning_effort: str | None) -> str:
    val = str(reasoning_effort or "medium").strip().lower()
    if val in ("none", "off", "0"):
        return ""
    if val in ("minimal", "low"):
        return f"{VIRTUAL_REPLY_TOOL} 呼び出し時は必要な前提確認のみ thought 引数へ書き、markdown 引数には純粋な回答本文だけを書くこと。"
    if val in ("high", "xhigh", "max", "ultra"):
        return (
            f"{VIRTUAL_REPLY_TOOL} 呼び出し時は thought 引数で前提確認・ツール成否の点検・注意点を簡潔に整理し、"
            "markdown 引数にはユーザー向けの最終回答本文のみを書くこと（thought の内容を markdown へ混ぜないこと）。"
        )
    return (
        f"{VIRTUAL_REPLY_TOOL} 呼び出し時は thought 引数で前提とツール成否を短く確認し、"
        "markdown 引数にはユーザー向けの最終回答本文のみを書くこと。"
    )


def _split_think_tag(text: str) -> tuple[str, str]:
    """
    @title 防御的 <think> 分離（ネスト・途中閉じ・未閉鎖対応）
    @description モデルが癖で markdown 内に <think>...</think> を混ぜた場合、
                 コードブロック外にある最後の </think> までを確実に thought 側へ分離する。
    """
    if not text:
        return "", ""
    thoughts: list[str] = []
    work = text

    # コードブロック外の最後の </think> を探す（思考途中で </think> を復唱しても本文漏れさせない）
    last_close: re.Match[str] | None = None
    for m in re.finditer(r"</think>", work, flags=re.IGNORECASE):
        if work[: m.start()].count("```") % 2 == 0:
            last_close = m
    if last_close is not None:
        head = work[: last_close.start()]
        tail = work[last_close.end() :]
        cleaned_head = re.sub(r"</?think>", "", head, flags=re.IGNORECASE).strip()
        if cleaned_head:
            thoughts.append(cleaned_head)
        work = tail.lstrip()

    # 残存する閉じた <think>...</think> を除去
    def _collect(m: re.Match[str]) -> str:
        t = m.group(1).strip()
        if t:
            thoughts.append(t)
        return ""

    work = _THINK_TAG_RE.sub(_collect, work)

    # 先頭に未閉鎖の <think> だけ残っている場合も分離
    if re.match(r"^\s*<think>", work, flags=re.IGNORECASE):
        stripped = re.sub(r"^\s*<think>", "", work, count=1, flags=re.IGNORECASE).strip()
        if stripped:
            thoughts.append(stripped)
        work = ""

    return "\n\n".join(thoughts), work.strip()


def _sanitize_markdown_and_extract_leaks(
    raw_markdown: str,
    explicit_thought: str = "",
    explicit_say: str = "",
) -> tuple[str, str, str]:
    """
    @title 構造化回答の防御的サニタイズと漏れ回収
    @description thought / markdown / say を分離しつつ、モデルが markdown 内に誤って書いた
                 <think>/<say> タグやプロンプト指示のオウム返しをコードブロックを壊さず除去する。
    @returns (reasoning_text, clean_markdown, final_say)
    """
    thought_parts: list[str] = []
    if explicit_thought and explicit_thought.strip():
        thought_parts.append(explicit_thought.strip())

    leaked_thought, work = _split_think_tag(raw_markdown or "")
    if leaked_thought:
        thought_parts.append(leaked_thought)

    # プロンプト指示のオウム返し（「を記述する。- 末尾に完了を知らせる...」）を先頭から除去
    work = _LEAKED_PROMPT_ECHO_RE.sub("", work).lstrip()

    # コードブロック外の <say>...</say> をすべて除去し、explicit_say が空なら有効な末尾 <say> だけ回収
    harvested_say = ""
    segments = _CODE_FENCE_RE.split(work)
    cleaned_segments: list[str] = []
    for seg_idx, seg in enumerate(segments):
        if seg_idx % 2 == 1:
            cleaned_segments.append(seg)
            continue

        def _strip_say(m: re.Match[str]) -> str:
            nonlocal harvested_say
            cand = " ".join((m.group(1) or "").split()).strip()
            # 指示文のプレースホルダ "..." 等は音声として採用しない
            if cand and cand not in ("...", "…", "・・・"):
                harvested_say = cand
            return "\n"

        seg_clean = _ANY_SAY_TAG_RE.sub(_strip_say, seg)
        seg_clean = _ORPHAN_SAY_TAG_RE.sub("", seg_clean)
        cleaned_segments.append(seg_clean)

    clean_md = "".join(cleaned_segments)
    # モデルが過去履歴を模倣して markdown 末尾に書いた `> 🔊 ...` 行を除去（say 未指定なら中身だけ回収）
    if "🔊" in clean_md:
        m_vq = _TRAILING_VOICE_QUOTE_RE.search(clean_md)
        if m_vq:
            if not explicit_say and not harvested_say:
                last_line = [ln.strip() for ln in m_vq.group(0).splitlines() if ln.strip().startswith(">")]
                if last_line:
                    harvested_say = re.sub(r"^>\s*🔊\s*", "", last_line[-1]).strip()
            clean_md = clean_md[: m_vq.start()].rstrip()
    clean_md = re.sub(r"\n{3,}", "\n\n", clean_md).strip()
    final_say = " ".join((explicit_say or harvested_say).split()).strip()
    # say 側にも誤ってタグが混入していれば除去
    final_say = _ORPHAN_SAY_TAG_RE.sub("", re.sub(r"</?think>", "", final_say, flags=re.IGNORECASE)).strip()
    return "\n\n".join(thought_parts).strip(), clean_md, final_say


def _has_bare_think_leak(text: str) -> bool:
    """タグ無しで思考メモ（前提整理・事実と推測の切り分け等）が本文へ漏れていないか判定する。"""
    s = (text or "").strip()
    if not s:
        return False
    hits = sum(1 for m in _LEAKED_THINK_MARKERS if m in s)
    if hits >= 2:
        return True
    if re.match(r"^(?:[-・*]\s*)?(?:前提整理|事実と推測の切り分け|ステップごとの論理検証)\s*[:：]", s):
        return True
    return False


def _build_thinking_config(model_name: str, reasoning_effort: str | None) -> dict[str, Any] | None:
    # extended-thinking のみ公式 thinkingLevel=LOW を必須付与（gemini-4-live では音声フォールバック誘発のため付けない）
    if "extended-thinking" in model_name.lower():
        return {"thinkingLevel": "LOW"}
    return None


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(it.get("text", "")) for it in content if isinstance(it, dict) and it.get("type") == "text"
        )
    return ""


def _extract_parts(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"text": content}] if content else []
    if isinstance(content, list):
        parts: list[dict[str, Any]] = []
        for it in content:
            if not isinstance(it, dict):
                continue
            if it.get("type") == "text" and it.get("text"):
                parts.append({"text": str(it["text"])})
            elif it.get("type") == "image_url":
                img_obj = it.get("image_url")
                url = img_obj.get("url", "") if isinstance(img_obj, dict) else str(img_obj or "")
                if url.startswith("data:") and ";base64," in url:
                    header, b64 = url.split(";base64,", 1)
                    parts.append({"inlineData": {"mimeType": header[5:] or "image/png", "data": b64}})
        return parts
    return []


def _smart_clip_tool_result(text: str, limit: int = MAX_TOOL_RESULT_CHARS, tool_name: str = "") -> str:
    """巨大なツール出力（web_extract 等）を先頭60%＋末尾40%に圧縮し、省略箇所と推測禁止を明示する。"""
    if not text or len(text) <= limit:
        return text
    head = int(limit * 0.6)
    tail = max(200, limit - head)
    omitted = len(text) - head - tail
    label = f"ツール `{tool_name}` の出力" if tool_name else "このツール出力"
    notice = (
        f"\n\n【⚠️ 長文省略通知: {label}は全{len(text)}文字のうち中央{omitted}文字が上限({limit}字)超過のため省略されました。"
        "省略部分を推測で補完して回答することは禁止です。必要なら範囲指定（read_file の offset/limit 等）で読み直すか、"
        f"「{label}が長すぎて中央{omitted}文字が読めなかった」とユーザーへ正直に伝えてください。】\n\n"
    )
    return f"{text[:head]}{notice}{text[-tail:]}"


def _convert_messages(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    sys_parts: list[str] = []
    turns: list[dict[str, Any]] = []
    id_to_name: dict[str, str] = {}
    for msg in messages:
        role = msg.get("role", "user")
        if role == "system":
            t = _extract_text(msg.get("content"))
            if t:
                sys_parts.append(t)
        elif role == "user":
            turns.append({"role": "user", "parts": _extract_parts(msg.get("content")) or [{"text": " "}]})
        elif role == "assistant":
            parts: list[dict[str, Any]] = []
            # 過去ターンのルーター付与 `> 🔊 ...` を履歴から外し、モデルが本文へ模倣出力するのを防ぐ
            t = _TRAILING_VOICE_QUOTE_RE.sub("", _extract_text(msg.get("content")).rstrip()).rstrip()
            if t:
                parts.append({"text": t})
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                fn_name = fn.get("name", "")
                tc_id = tc.get("id") or f"call_{uuid.uuid4().hex[:12]}"
                id_to_name[tc_id] = fn_name
                raw_args = fn.get("arguments", "{}")
                try:
                    parsed = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except Exception:
                    parsed = {"raw": str(raw_args)}
                parts.append({
                    "functionCall": {
                        "id": tc_id,
                        "name": fn_name,
                        "args": parsed if isinstance(parsed, dict) else {"value": parsed},
                    }
                })
            if parts:
                turns.append({"role": "model", "parts": parts})
        elif role == "tool":
            tc_id = msg.get("tool_call_id", "")
            fn_name = msg.get("name") or id_to_name.get(tc_id, "tool")
            clipped_res = _smart_clip_tool_result(_extract_text(msg.get("content")), tool_name=fn_name)
            turns.append({
                "role": "user",
                "parts": [{"functionResponse": {"id": tc_id, "name": fn_name, "response": {"result": clipped_res}}}],
            })
    return "\n\n".join(sys_parts), turns


def _compact_turns(
    turns: list[dict[str, Any]],
    max_turns: int = MAX_RECONNECT_TURNS,
    old_part_chars: int = MAX_OLD_PART_CHARS,
    state_summary: str = "",
) -> list[dict[str, Any]]:
    """
    @title 再接続・セッション引き継ぎ用の履歴圧縮
    @description 長期セッションで履歴が上限を超えた際、先頭の元のユーザー依頼をゴールアンカーとして
                 保持した上で直近 max_turns 件へ圧縮し、古いツール出力を短縮する。
                 引き継ぎ時は作業状態台帳（作成済みファイル・未解消エラー）も先頭に注入する。
    """
    goal_anchor_text = ""
    if len(turns) > max_turns:
        # 引き継ぎ時に元の依頼内容を見失わないよう、最初の通常ユーザー発話をアンカー抽出
        for t in turns:
            parts = t.get("parts") or []
            if t.get("role") == "user" and parts and not all("functionResponse" in p for p in parts):
                raw_goal = " ".join(str(p.get("text") or "") for p in parts if isinstance(p, dict) and "text" in p).strip()
                if raw_goal:
                    goal_anchor_text = raw_goal[:400]
                break

        sliced = turns[-max_turns:]
        start_idx = 0
        for i, t in enumerate(sliced):
            parts = t.get("parts") or []
            if t.get("role") == "user" and parts and not all("functionResponse" in p for p in parts):
                start_idx = i
                break
        turns = sliced[start_idx:]
        if not turns:
            # 全てツール往復だった場合でも先頭が孤立 functionResponse にならないよう安全に切り出す
            turns = sliced[-2:]

    if len(turns) <= 2:
        out = list(turns)
    else:
        # 現在進行中タスクの起点となる「直近の通常ユーザー発話（@url 添付や長文依頼を含む）」から末尾までは一切切り詰めない
        last_user_idx = len(turns) - 2
        for idx in range(len(turns) - 1, -1, -1):
            parts = turns[idx].get("parts") or []
            if turns[idx].get("role") == "user" and parts and not all("functionResponse" in p for p in parts):
                last_user_idx = idx
                break
        cutoff = min(len(turns) - 2, last_user_idx)
        out = []
        for idx, t in enumerate(turns):
            if idx >= cutoff:
                out.append(t)
                continue
            new_parts: list[dict[str, Any]] = []
            for p in t.get("parts") or []:
                if not isinstance(p, dict):
                    continue
                if "text" in p and isinstance(p["text"], str) and len(p["text"]) > old_part_chars:
                    # 過去ターンでも末尾の結論や添付要点を残すため先頭65%＋末尾35%で圧縮し、省略事実を明示する
                    orig_len = len(p["text"])
                    head = int(old_part_chars * 0.65)
                    tail = max(120, old_part_chars - head)
                    omitted = max(0, orig_len - head - tail)
                    notice = (
                        f"\n【⚠️ 過去ターン長文省略: 全{orig_len}字のうち中央{omitted}字を省略。"
                        "省略部分は推測せず、必要なら『過去メッセージが長すぎて中央が読めなかった』と正直に伝えること】\n"
                    )
                    new_parts.append({"text": f"{p['text'][:head]}{notice}{p['text'][-tail:]}"})
                elif "functionResponse" in p and isinstance(p["functionResponse"], dict):
                    fr = dict(p["functionResponse"])
                    resp = dict(fr.get("response") or {})
                    if isinstance(resp.get("result"), str) and len(resp["result"]) > old_part_chars:
                        orig_len = len(resp["result"])
                        head = int(old_part_chars * 0.65)
                        tail = max(120, old_part_chars - head)
                        omitted = max(0, orig_len - head - tail)
                        fname = str(fr.get("name") or "tool")
                        notice = (
                            f"\n【⚠️ 過去ツール長文省略: `{fname}` 全{orig_len}字のうち中央{omitted}字を省略。"
                            "省略部分は推測せず未確認と伝えるか再取得すること】\n"
                        )
                        resp["result"] = f"{resp['result'][:head]}{notice}{resp['result'][-tail:]}"
                    fr["response"] = resp
                    new_parts.append({"functionResponse": fr})
                else:
                    new_parts.append(p)
            out.append({"role": t.get("role", "user"), "parts": new_parts or [{"text": " "}]})

    anchor_blocks: list[str] = []
    if goal_anchor_text:
        first_txt = ""
        if out and out[0].get("role") == "user":
            first_txt = " ".join(str(p.get("text") or "") for p in (out[0].get("parts") or []) if isinstance(p, dict))
        if goal_anchor_text[:60] not in first_txt:
            anchor_blocks.append(f"[引き継ぎ・元の依頼]: {goal_anchor_text}")
    if state_summary:
        anchor_blocks.append(state_summary)
    if anchor_blocks:
        out.insert(0, {"role": "user", "parts": [{"text": "\n\n".join(anchor_blocks)}]})
        out.insert(1, {"role": "model", "parts": [{"text": "了解しました。作業状態と元の依頼を引き継いで継続します。"}]})
    return out


class GeminiLiveBackend:
    """WebSocket セッション再利用と多段フォールバックを管理する Gemini Live バックエンド。"""

    def __init__(self, session_max_age_sec: int = 480, ws_timeout_sec: int = 90) -> None:
        self._lock = asyncio.Lock()
        self._ws: Any = None
        self._created_at: float = 0.0
        self._setup_hash: str = ""
        self._sent_turn_count: int = 0
        self._history_prefix_hash: str = ""
        self._ws_tool_turns: int = 0
        self._ws_sent_chars: int = 0
        self._pending_virtual_calls: list[dict[str, str]] = []
        self._session_max_age_sec = session_max_age_sec
        self._ws_timeout_sec = ws_timeout_sec

    async def close(self) -> None:
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
        self._ws = None
        self._created_at = 0.0
        self._setup_hash = ""
        self._sent_turn_count = 0
        self._history_prefix_hash = ""
        self._ws_tool_turns = 0
        self._ws_sent_chars = 0
        self._pending_virtual_calls = []

    @staticmethod
    def _turns_hash(turns_slice: list[dict[str, Any]]) -> str:
        raw = json.dumps(turns_slice, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def _is_alive(self) -> bool:
        if self._ws is None:
            return False
        if (time.monotonic() - self._created_at) >= self._session_max_age_sec:
            return False
        state = getattr(self._ws, "state", None)
        return getattr(state, "name", "") == "OPEN" if state is not None else not getattr(self._ws, "closed", True)

    async def _ensure_connected(
        self, api_key: str, setup_cfg: dict[str, Any], turns: list[dict[str, Any]]
    ) -> tuple[Any, bool]:
        setup_hash = hashlib.sha256(
            json.dumps(setup_cfg, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        total_turns = len(turns)
        # 予防的セッション引き継ぎ: 連続ツール回数または再利用中の追加累積文字数が閾値に達したら壊れる前に新鮮 WS へ張り替え
        # 初回接続の履歴送信のみで毎ターン再接続ループに陥らないよう、文字数基準は tool_turns >= 2 を必須とする
        needs_handoff = (
            self._ws_tool_turns >= MAX_WS_TOOL_TURNS
            or (self._ws_tool_turns >= 2 and self._ws_sent_chars >= MAX_WS_CUMULATIVE_CHARS)
        )
        if needs_handoff and self._ws is not None:
            print(
                f"[live-backend] proactive session handoff "
                f"(tool_turns={self._ws_tool_turns}, sent_chars={self._ws_sent_chars}) -> fresh WS",
                flush=True,
            )

        # H-3 対策: 既送信ターンまでの履歴プレフィックスが完全一致する場合のみ WS を再利用（別セッション混線防止）
        if (
            not needs_handoff
            and self._is_alive()
            and setup_hash == self._setup_hash
            and self._sent_turn_count > 0
            and total_turns > self._sent_turn_count
            and self._turns_hash(turns[: self._sent_turn_count]) == self._history_prefix_hash
        ):
            return self._ws, False
        await self.close()
        ws = await websockets.connect(f"{GEMINI_WS_BASE}?key={api_key}", max_size=None, open_timeout=20)
        await ws.send(json.dumps({"setup": setup_cfg}))
        ack = json.loads(await asyncio.wait_for(ws.recv(), timeout=20))
        if "setupComplete" not in ack:
            await ws.close()
            raise RuntimeError(f"Gemini Live setup failed: {ack}")
        self._ws = ws
        self._created_at = time.monotonic()
        self._setup_hash = setup_hash
        self._sent_turn_count = 0
        self._history_prefix_hash = ""
        return ws, True

    async def _run_single(
        self,
        api_key: str,
        model_name: str,
        messages: list[dict[str, Any]],
        openai_tools: list[dict[str, Any]] | None,
        reasoning_effort: str | None,
        router_hint: str,
        say_instruction: str,
        enable_say: bool = False,
        restore_packet_provider: Callable[[], str] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        task_state: TaskToolState = analyze_task_tool_state(messages)
        system_text, turns = _convert_messages(messages)
        thinking_cfg = _build_thinking_config(model_name, reasoning_effort)
        non_blocking = bool(thinking_cfg and "thinkingLevel" in thinking_cfg)
        think_enabled_base = str(reasoning_effort or "medium").strip().lower() not in ("none", "off", "0")
        use_say_field = bool(enable_say or ("VOICE NOTIFY" in say_instruction))
        gen_cfg: dict[str, Any] = {"responseModalities": ["AUDIO"]}
        if thinking_cfg:
            gen_cfg["thinkingConfig"] = thinking_cfg
        model_path = model_name if model_name.startswith("models/") else f"models/{model_name}"

        def _build_setup_cfg(recovery_mode: bool) -> dict[str, Any]:
            # リカバリ引き継ぎ時は思考指示・think ツールを外して実行/最終回答に集中させる
            use_think = think_enabled_base and not recovery_mode
            tools_payload = _convert_tools(
                openai_tools,
                non_blocking=non_blocking,
                enable_think_tool=use_think,
                require_say=use_say_field,
            )
            think_guide = "" if recovery_mode else _think_instruction(reasoning_effort)
            say_guide = (
                f"[VOICE FIELD] ユーザーへの最終回答時、声で一言知らせる必要がある場合のみ "
                f"{VIRTUAL_REPLY_TOOL} の say 引数に短い1〜2文（英単語はカタカナ、絵文字可）を書くこと。"
                "markdown 本文へ <say> タグは書かないこと。不要・失敗時は空文字可。"
                if use_say_field
                else ""
            )
            recovery_rule = (
                "[RECOVERY HANDOFF] 直前の応答が途中で途切れたため、思考メモや前提整理は一切書かず、"
                f"直ちに必要な実ツールまたは {VIRTUAL_REPLY_TOOL} ツールを実行して作業を完遂すること。"
                if recovery_mode
                else ""
            )
            # Live API へは XML <say> 指示を渡さず、ローカルUI等の補助指示のみ通す
            extra_sys = re.sub(r"\[VOICE NOTIFY\][^\n]*", "", say_instruction or "").strip()
            rule_parts = [VIRTUAL_REPLY_INSTRUCTION, recovery_rule, think_guide, say_guide, extra_sys]
            active_rule = " ".join(p for p in rule_parts if p).strip()
            full_system = f"{active_rule}\n\n{system_text}\n\n{active_rule}" if system_text else active_rule
            return {
                "model": model_path,
                "generationConfig": gen_cfg,
                "outputAudioTranscription": {},
                "systemInstruction": {"parts": [{"text": full_system}]},
                "tools": tools_payload,
            }

        if turns and turns[-1].get("role") == "user":
            last_parts = turns[-1].get("parts") or []
            if last_parts and all("functionResponse" in p for p in last_parts):
                tool_directive = task_state.build_function_response_directive(VIRTUAL_REPLY_TOOL)
                for p in last_parts:
                    fr = dict(p["functionResponse"])
                    resp_obj = dict(fr.get("response") or {})
                    resp_obj["_output_rule"] = tool_directive
                    fr["response"] = resp_obj
                    p["functionResponse"] = fr
            else:
                reminder = f"(注: 追加の実ツールが不要なら音声で喋らず必ず {VIRTUAL_REPLY_TOOL} ツールで最終回答すること)"
                if last_parts and "text" in last_parts[-1]:
                    suffix = f"\n{router_hint}\n{reminder}" if router_hint else f"\n{reminder}"
                    last_parts[-1] = {"text": last_parts[-1]["text"] + suffix}
                else:
                    last_parts.append({"text": f"{router_hint}\n{reminder}" if router_hint else reminder})
                    turns[-1]["parts"] = last_parts

        recovery_mode = False
        cached_ws_restore: str | None = None
        async with self._lock:
            for attempt in range(2):
                setup_cfg = _build_setup_cfg(recovery_mode=recovery_mode)
                ws, reconnected = await self._ensure_connected(api_key, setup_cfg, turns)
                if reconnected:
                    handoff_parts: list[str] = []
                    active_max_turns = RECOVERY_RECONNECT_TURNS if recovery_mode else MAX_RECONNECT_TURNS
                    # Stage 2.5 経路 B: 圧縮で過去ターンが実際に切り詰められる時、またはリカバリ再接続時のみ復元パケットを注入
                    # （短い会話で全ターンがそのまま delta_turns に収まる場合は重複注入による文脈汚染を防ぐ）
                    needs_ws_restore = recovery_mode or (len(turns) > active_max_turns)
                    if restore_packet_provider is not None and needs_ws_restore:
                        if cached_ws_restore is None:
                            try:
                                cached_ws_restore = await asyncio.to_thread(restore_packet_provider)
                            except Exception:
                                cached_ws_restore = ""
                        if cached_ws_restore:
                            handoff_parts.append(cached_ws_restore)
                    ts_summary = task_state.summary_for_handoff()
                    if ts_summary:
                        handoff_parts.append(ts_summary)
                    handoff_summary = "\n\n".join(handoff_parts)
                    delta_turns = (
                        _compact_turns(
                            turns,
                            max_turns=RECOVERY_RECONNECT_TURNS,
                            old_part_chars=RECOVERY_OLD_PART_CHARS,
                            state_summary=handoff_summary,
                        )
                        if recovery_mode
                        else _compact_turns(turns, state_summary=handoff_summary)
                    )
                else:
                    delta_turns = turns[self._sent_turn_count :]
                if (
                    not reconnected
                    and len(delta_turns) >= 2
                    and delta_turns[0].get("role") == "model"
                    and all("functionCall" in p or "text" in p for p in delta_turns[0].get("parts") or [])
                ):
                    delta_turns = delta_turns[1:]

                if (
                    not reconnected
                    and delta_turns
                    and all(
                        t.get("role") == "user" and all("functionResponse" in p for p in t.get("parts") or [])
                        for t in delta_turns
                    )
                ):
                    payload: dict[str, Any] = {
                        "toolResponse": {
                            "functionResponses": [p["functionResponse"] for t in delta_turns for p in t.get("parts") or []]
                        }
                    }
                else:
                    payload = {"clientContent": {"turns": delta_turns, "turnComplete": True}}

                received_output = False
                received_final_output = False
                awaiting_after_think = False
                post_think_empty_completes = 0
                think_steps = 0
                failure_bounces = 0
                verify_bounces = 0
                leak_bounces = 0
                buffered_out_trans: list[str] = []
                buffered_model_text: list[str] = []
                retry_fresh = False
                turn_deadline = time.monotonic() + self._ws_timeout_sec
                try:
                    if not reconnected:
                        while True:
                            try:
                                await asyncio.wait_for(ws.recv(), timeout=0.05)
                            except asyncio.TimeoutError:
                                break
                        if self._pending_virtual_calls:
                            pending_resps = [
                                {"id": it["id"], "name": it["name"], "response": {"ok": True, "_note": "delivered_do_not_reply"}}
                                for it in self._pending_virtual_calls
                            ]
                            self._pending_virtual_calls = []
                            await ws.send(json.dumps({"toolResponse": {"functionResponses": pending_resps}}))
                            drain_deadline = time.monotonic() + 2.5
                            while time.monotonic() < drain_deadline:
                                remain = min(0.35, max(0.05, drain_deadline - time.monotonic()))
                                try:
                                    d_obj = json.loads(await asyncio.wait_for(ws.recv(), timeout=remain))
                                    if (d_obj.get("serverContent") or {}).get("turnComplete"):
                                        break
                                except asyncio.TimeoutError:
                                    break

                    payload_str = json.dumps(payload)
                    await ws.send(payload_str)
                    self._sent_turn_count = len(turns)
                    self._history_prefix_hash = self._turns_hash(turns)
                    # 初回接続の履歴本体ではなく、同一 WS 再利用中の増分送信文字数のみをカウントする
                    if not reconnected:
                        self._ws_sent_chars += len(payload_str)
                    if "toolResponse" in payload:
                        self._ws_tool_turns += 1

                    while True:
                        remain_turn = turn_deadline - time.monotonic()
                        if remain_turn <= 0:
                            raise asyncio.TimeoutError("Gemini Live turn deadline exceeded")
                        recv_timeout = (
                            min(3.0, remain_turn)
                            if (awaiting_after_think and post_think_empty_completes > 0)
                            else remain_turn
                        )
                        try:
                            data = json.loads(await asyncio.wait_for(ws.recv(), timeout=recv_timeout))
                        except asyncio.TimeoutError:
                            if awaiting_after_think and post_think_empty_completes > 0:
                                yield {"type": "done"}
                                return
                            raise

                        if "toolCall" in data:
                            fcalls = data["toolCall"].get("functionCalls") or []
                            if fcalls:
                                think_calls = [fc for fc in fcalls if fc.get("name") == VIRTUAL_THINK_TOOL]
                                real_calls = [fc for fc in fcalls if fc.get("name") not in (VIRTUAL_REPLY_TOOL, VIRTUAL_THINK_TOOL)]
                                virtual_calls = [fc for fc in fcalls if fc.get("name") == VIRTUAL_REPLY_TOOL]

                                if think_calls and not real_calls and not virtual_calls:
                                    think_steps += 1
                                    fn_resps = []
                                    for fc in think_calls:
                                        note = str((fc.get("args") or {}).get("note", "")).strip()
                                        if note:
                                            received_output = True
                                            yield {"type": "reasoning", "text": note}
                                        hint = (
                                            f"思考上限に達しました。直ちに必要な実ツールまたは {VIRTUAL_REPLY_TOOL} を実行してください。"
                                            if think_steps >= MAX_THINK_STEPS_PER_TURN
                                            else f"思考完了。必要な実ツール、または音声で喋らず {VIRTUAL_REPLY_TOOL} を実行してください。"
                                        )
                                        fn_resps.append({
                                            "id": fc.get("id") or f"call_{uuid.uuid4().hex[:12]}",
                                            "name": VIRTUAL_THINK_TOOL,
                                            "response": {"ok": True, "_next": hint},
                                        })
                                    awaiting_after_think = True
                                    post_think_empty_completes = 0
                                    while True:
                                        try:
                                            await asyncio.wait_for(ws.recv(), timeout=0.05)
                                        except asyncio.TimeoutError:
                                            break
                                    await ws.send(json.dumps({"toolResponse": {"functionResponses": fn_resps}}))
                                    continue

                                if think_calls:
                                    for fc in think_calls:
                                        note = str((fc.get("args") or {}).get("note", "")).strip()
                                        if note:
                                            received_output = True
                                            yield {"type": "reasoning", "text": note}

                                if real_calls:
                                    converted = [
                                        {
                                            "index": idx,
                                            "id": fc.get("id") or f"call_{uuid.uuid4().hex[:12]}",
                                            "type": "function",
                                            "function": {
                                                "name": fc.get("name", ""),
                                                "arguments": json.dumps(fc.get("args") or {}, ensure_ascii=False),
                                            },
                                        }
                                        for idx, fc in enumerate(real_calls)
                                    ]
                                    if think_calls:
                                        await self.close()
                                    yield {"type": "tool_calls", "tool_calls": converted}
                                    return

                                if virtual_calls:
                                    raw_md = "\n".join(str((fc.get("args") or {}).get("markdown", "")) for fc in virtual_calls).strip()
                                    raw_th = "\n".join(str((fc.get("args") or {}).get("thought", "")) for fc in virtual_calls).strip()
                                    raw_say = " ".join(str((fc.get("args") or {}).get("say", "")) for fc in virtual_calls).strip()
                                    reasoning_text, clean_text, final_say = _sanitize_markdown_and_extract_leaks(
                                        raw_md, explicit_thought=raw_th, explicit_say=raw_say
                                    )

                                    # 状態確認ゲート①: 本文にタグ無し思考メモが漏れた場合は WS 内で1回差し戻し
                                    bounce_msg = ""
                                    if _has_bare_think_leak(clean_text) and leak_bounces < 1:
                                        leak_bounces += 1
                                        bounce_msg = (
                                            "【出力整形NG】思考メモ（前提整理・事実と推測の切り分け等）が `markdown` に混入しました。"
                                            "思考メモは `thought` 引数のみに書き、`markdown` 引数にはユーザー向けの最終回答本文だけを入れて再出力してください。"
                                        )
                                        print("[live-backend] state-check gate bounce (think_leak)", flush=True)
                                    else:
                                        # 状態確認ゲート②: ツール実行台帳との整合性チェック（失敗隠し・未検証コード完了を検出）
                                        gate = evaluate_reply_gate(
                                            task_state,
                                            clean_text,
                                            final_say,
                                            failure_bounces=failure_bounces,
                                            verify_bounces=verify_bounces,
                                        )
                                        if gate.action == "bounce_failure":
                                            failure_bounces += 1
                                            bounce_msg = gate.feedback
                                            print(
                                                f"[live-backend] state-check gate bounce (failure #{failure_bounces})",
                                                flush=True,
                                            )
                                        elif gate.action == "bounce_verify":
                                            verify_bounces += 1
                                            bounce_msg = gate.feedback
                                            print(
                                                f"[live-backend] state-check gate bounce (verify #{verify_bounces})",
                                                flush=True,
                                            )
                                        else:
                                            if gate.alert_footer:
                                                clean_text = f"{clean_text}\n\n{gate.alert_footer}" if clean_text else gate.alert_footer
                                            if gate.suppress_celebratory_say:
                                                final_say = ""

                                    if bounce_msg:
                                        # ユーザーへは出力せず、同一 Live WS 内でツール返却としてフィードバック差し戻し
                                        bounce_resps = [
                                            {
                                                "id": fc.get("id") or f"call_{uuid.uuid4().hex[:12]}",
                                                "name": fc.get("name", VIRTUAL_REPLY_TOOL),
                                                "response": {
                                                    "ok": False,
                                                    "_state_check_failed": True,
                                                    "_feedback": bounce_msg,
                                                },
                                            }
                                            for fc in (think_calls + virtual_calls)
                                        ]
                                        awaiting_after_think = True
                                        post_think_empty_completes = 0
                                        while True:
                                            try:
                                                await asyncio.wait_for(ws.recv(), timeout=0.05)
                                            except asyncio.TimeoutError:
                                                break
                                        await ws.send(json.dumps({"toolResponse": {"functionResponses": bounce_resps}}))
                                        continue

                                    self._pending_virtual_calls = [
                                        {"id": fc.get("id") or f"call_{uuid.uuid4().hex[:12]}", "name": fc.get("name", VIRTUAL_REPLY_TOOL)}
                                        for fc in (think_calls + virtual_calls)
                                    ]
                                    if reasoning_text:
                                        yield {"type": "reasoning", "text": reasoning_text}
                                    if clean_text:
                                        yield {"type": "text", "text": clean_text}
                                    if final_say and use_say_field:
                                        yield {"type": "say", "text": final_say}
                                    yield {"type": "done"}
                                    return

                        sc = data.get("serverContent")
                        if not sc:
                            continue
                        out_trans = sc.get("outputTranscription")
                        if isinstance(out_trans, dict) and out_trans.get("text"):
                            received_final_output = True
                            buffered_out_trans.append(str(out_trans["text"]))
                        model_turn = sc.get("modelTurn")
                        if isinstance(model_turn, dict):
                            for part in model_turn.get("parts") or []:
                                if isinstance(part, dict) and part.get("text") and not part.get("thought"):
                                    received_final_output = True
                                    buffered_model_text.append(str(part["text"]))
                        if sc.get("turnComplete"):
                            if awaiting_after_think and not received_final_output:
                                post_think_empty_completes += 1
                                continue
                            if received_final_output or reconnected:
                                raw_fallback = "".join(buffered_model_text or buffered_out_trans).strip()
                                if raw_fallback:
                                    fb_gate_fail = bool(
                                        task_state.unresolved_failures
                                        and evaluate_reply_gate(task_state, raw_fallback, "").action == "bounce_failure"
                                    )
                                    if attempt == 0 and not received_output and (_is_corrupted_audio_fallback(raw_fallback) or fb_gate_fail):
                                        reason_tag = "false_completion_fallback" if fb_gate_fail else "corrupted_audio_fallback"
                                        print(
                                            f"[live-backend] {reason_tag} detected "
                                            f"(chars={len(raw_fallback)}) -> recovery handoff (no-think, compacted WS)",
                                            flush=True,
                                        )
                                        await self.close()
                                        recovery_mode = True
                                        retry_fresh = True
                                        break
                                    # H-5 対策＋サニタイズ: 音声フォールバックでも <think>/<say> を確実に分離する
                                    fb_think, fb_clean, fb_say = _sanitize_markdown_and_extract_leaks(raw_fallback)
                                    fb_gate = evaluate_reply_gate(
                                        task_state,
                                        fb_clean,
                                        fb_say,
                                        failure_bounces=MAX_FAILURE_BOUNCES,
                                        verify_bounces=1,
                                    )
                                    if fb_gate.alert_footer:
                                        fb_clean = f"{fb_clean}\n\n{fb_gate.alert_footer}" if fb_clean else fb_gate.alert_footer
                                    if fb_gate.suppress_celebratory_say:
                                        fb_say = ""
                                    received_output = True
                                    if fb_think:
                                        yield {"type": "reasoning", "text": fb_think}
                                    if fb_clean:
                                        yield {"type": "text", "text": fb_clean}
                                    if fb_say and use_say_field:
                                        yield {"type": "say", "text": fb_say}
                                yield {"type": "done"}
                                return
                    if retry_fresh:
                        continue
                except asyncio.CancelledError:
                    # H-4 対策: クライアント切断・キャンセル時も WS を確実に閉じて次回混線を防ぐ
                    await self.close()
                    raise
                except Exception:
                    await self.close()
                    if attempt == 0 and not received_output:
                        continue
                    raise

    async def run_turn(
        self,
        api_key: str,
        primary_model: str,
        fallback_models: list[str],
        messages: list[dict[str, Any]],
        openai_tools: list[dict[str, Any]] | None,
        reasoning_effort: str | None = None,
        router_hint: str = "",
        say_instruction: str = "",
        enable_say: bool = False,
        restore_packet_provider: Callable[[], str] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        candidates = [primary_model] + [m for m in fallback_models if m != primary_model]
        last_exc: Exception | None = None
        saw_quota = False
        for idx, cand in enumerate(candidates):
            yielded = False
            try:
                async for ev in self._run_single(
                    api_key,
                    cand,
                    messages,
                    openai_tools,
                    reasoning_effort,
                    router_hint,
                    say_instruction,
                    enable_say=enable_say,
                    restore_packet_provider=restore_packet_provider,
                ):
                    yielded = True
                    yield ev
                return
            except Exception as exc:
                last_exc = exc
                if any(k in f"{type(exc).__name__}: {exc}".lower() for k in _QUOTA_ERR_KEYWORDS):
                    saw_quota = True
                if yielded:
                    raise
                if idx + 1 < len(candidates):
                    print(
                        f"[live-backend] fallback: {cand} failed ({_redact_api_key(str(exc), api_key)}) -> {candidates[idx + 1]}",
                        flush=True,
                    )
                    continue
                if saw_quota:
                    yield {"type": "text", "text": TPM_WAIT_NOTICE}
                    yield {"type": "done"}
                    return
                raise
        if last_exc:
            raise last_exc
