"""
@title Stage 1: 機械的セキュアタグ化フィルター (secure_tags.py)
@description APIキー・パスワード・電話番号・メールアドレス・カード番号・Windowsユーザーパス、
             および tags.yaml に登録した固有情報（自宅住所など）を
             <自宅の住所> や <APIキー> などの意味付きセキュアタグへ機械的に置換する。
             案A（完全片道・復号コンテナなし）を標準としつつ、将来案B（DPAPI保護コンテナ）を
             差し込めるよう SecureTagVault インターフェースを分離している。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import unicodedata
from typing import Any

from crypto_store import decrypt_secret

# 画像 base64 等のバイナリ項目はタグ化処理の対象外にする
_SKIP_DICT_KEYS = {"data", "mimeType", "mime_type"}

# 汎用的な機密・個人情報パターン -> セキュアタグ
_BUILTIN_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "<秘密鍵>"),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}\b"), "<Google_APIキー>"),
    ("openai_api_key", re.compile(r"\bsk-(?:proj-)?[0-9A-Za-z_\-]{20,}\b"), "<OpenAI_APIキー>"),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "<AWSアクセスキー>"),
    ("slack_token", re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{10,}\b"), "<Slackトークン>"),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[0-9A-Za-z]{20,}\b"), "<GitHubトークン>"),
    ("bearer_token", re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._\-]{20,}\b"), r"\1<認証トークン>"),
    (
        "kv_secret",
        re.compile(
            r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token|cvv|cvc|pin)"
            r"(\s*[:=]\s*[\"']?)([^\s\"',;]{3,})([\"']?)"
        ),
        r"\1\2<機密情報>\4",
    ),
    (
        "jp_secret",
        re.compile(
            r"(パスワード|パスコード|暗証番号|セキュリティコード|PIN|ワンタイムパスワード|認証コード|復旧コード|リカバリーコード|秘密鍵|トークン|APIキー)"
            r"(\s*(?:は|が|[:：=])\s*[\"「『']?)([A-Za-z0-9０-９Ａ-Ｚａ-ｚ!@#$%^&*_\-+=.?/]{3,})([\"」』']?)",
            re.IGNORECASE,
        ),
        r"\1\2<パスワード>\4",
    ),
    (
        "jp_secret_question",
        re.compile(
            r"(秘密の質問の答え|秘密の質問|合言葉|母の旧姓)"
            r"(\s*(?:は|が|[:：=])\s*[\"「『']?)([^\s、。！？?\"」』']{2,24})([\"」』']?)"
        ),
        r"\1\2<秘密の質問の答え>\4",
    ),
    ("email", re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"), "<メールアドレス>"),
    # ※ 住所・郵便番号・電話番号は公的機関や店舗の検索を妨げないよう無差別マスクせず、tags.json 登録分のみ保護する
    ("win_user_path", re.compile(r"(?i)([A-Za-z]:\\{1,2}Users\\{1,2})([^\\/\s\"']+)"), r"\1<ユーザー名>"),
]

# Stage 2 が安全に中立化できる組み込みセキュアタグ名一覧（C-3 バイパス防止用ホワイトリスト）
BUILTIN_KNOWN_TAGS: tuple[str, ...] = (
    "<APIキー>",
    "<AWSアクセスキー>",
    "<秘密鍵>",
    "<パスワード>",
    "<秘密の質問の答え>",
    "<メールアドレス>",
    "<ユーザー名>",
    "<カード番号>",
)

# 全角数字・全角ハイフン・全角スペース混じりのクレジットカード番号候補も拾う
_CARD_CANDIDATE_RE = re.compile(r"(?<![0-9０-９])(?:[0-9０-９][-−ー―‐–\s　]?){13,19}(?![0-9０-９])")


def _luhn_ok(digits: str) -> bool:
    """Luhn アルゴリズムでクレジットカード番号らしさを判定する（誤検知防止）。"""
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    total = 0
    rev = digits[::-1]
    for i, ch in enumerate(rev):
        n = int(ch)
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


@dataclass
class TagResult:
    """セキュアタグ化の実行結果。"""

    text: str
    applied_tags: list[str]


class SecureTagVault:
    """
    @title セキュアタグ・ボルト抽象インターフェース
    @description 案A（one_way）では実値を一切保持しない。
                 将来案B（dpapi_vault）を導入する際は、サブクラスで OS 資格情報保護下の
                 store / resolve を実装するだけでルーター本体を変えずに切り替えられる。
    """

    def __init__(self, mode: str = "one_way") -> None:
        self.mode = mode

    def record(self, tag: str, raw_value: str) -> None:
        """案A (one_way) では安全のため実値を一切記録しない。"""
        return

    def resolve_for_display(self, text: str) -> str:
        """案A (one_way) ではタグのまま返す。"""
        return text


# 住所の区切り文字（ハイフン類・丁目・番地・番・号・の・空白の混在に対応）
_ADDR_SEP_RE = r"[\s　]*(?:丁目|番地|番|号|の|[-−ー―‐–])[\s　]*"
_ADDR_TAIL_RE = r"(?:[\s　]*(?:番地|番|号))?"
_KANJI_DIGITS = {"0": "〇零", "1": "一", "2": "二", "3": "三", "4": "四", "5": "五", "6": "六", "7": "七", "8": "八", "9": "九"}


def _num_token_regex(num_str: str) -> str:
    """半角数字文字列（例: '12'）を半角・全角・漢数字（十二 / 一二）にマッチする正規表現へ変換する。"""
    norm = unicodedata.normalize("NFKC", num_str)
    if not norm.isdigit():
        return re.escape(norm)
    # 1桁ずつ半角・全角（例: [1１][2２]）
    hw_fw = "".join(f"[{ch}{chr(ord(ch) + 0xFEE0)}]" for ch in norm)
    alts = [hw_fw]
    # 1〜99 の漢数字表現（例: 12 -> 十二 / 一二）も追加
    n = int(norm)
    if 1 <= n <= 9:
        alts.append(_KANJI_DIGITS[str(n)][0])
    elif 10 <= n <= 99:
        tens, ones = divmod(n, 10)
        k_tens = "" if tens == 1 else _KANJI_DIGITS[str(tens)][0]
        k_ones = "" if ones == 0 else _KANJI_DIGITS[str(ones)][0]
        alts.append(f"{k_tens}十{k_ones}")
        alts.append("".join(_KANJI_DIGITS[c][0] for c in norm))
    return "(?:" + "|".join(dict.fromkeys(alts)) + ")"


def _compile_address_pattern(raw_address: str) -> re.Pattern[str] | None:
    """
    @title 日本語住所の表記揺れ吸収パターン生成
    @description '東京都渋谷区大字秘密字テスト1-12-9' のような1文字列から、
                 都道府県/市区町村省略・大字/字の省略・全角半角・1丁目12-9混在・
                 漢数字・スペース有無をすべて吸収する正規表現を生成する。
    @param raw_address tags.json に書かれた基準住所
    @returns コンパイル済み正規表現（解析不能時は None）
    """
    norm = unicodedata.normalize("NFKC", raw_address).strip()
    m = re.match(
        r"^(?P<pref>(?:東京都|北海道|(?:京都|大阪)府|[^\s、。]{2,3}県))?"
        r"[\s　]*(?P<city>[^\s、。0-9]+?[市区町村郡])?"
        r"[\s　]*(?P<town>[^\s、。0-9]+?)"
        r"[\s　]*(?P<nums>\d+(?:(?:丁目|番地|番|号|の|[-−ー―‐–])\d+)*)(?:番地|番|号)?"
        r"(?:[\s　]+(?P<bldg>.+))?$",
        norm,
    )
    if not m:
        return None
    pref = (m.group("pref") or "").strip()
    city = (m.group("city") or "").strip()
    town = (m.group("town") or "").strip()
    nums = re.findall(r"\d+", m.group("nums") or "")
    if not town or not nums:
        return None

    parts: list[str] = []
    if pref:
        parts.append(f"(?:{re.escape(pref)}[\\s　]*)?")
    if city:
        parts.append(f"(?:{re.escape(city)}[\\s　]*)?")

    # 町名中の「大字」「字」は入力時に省略されてもマッチするよう任意化
    town_tokens = re.split(r"(大字|字)", town)
    town_re_parts: list[str] = []
    for tok in town_tokens:
        if not tok:
            continue
        if tok in ("大字", "字"):
            town_re_parts.append(f"(?:{tok}[\\s　]*)?")
        else:
            town_re_parts.append(f"{re.escape(tok)}[\\s　]*")
    parts.append("".join(town_re_parts))

    # 番地パーツ（1-12-9 / １丁目12-9 / 1丁目12番9号 / 1の12の9 / 一丁目十二番九号 すべて対応）
    num_re = _ADDR_SEP_RE.join(_num_token_regex(n) for n in nums) + _ADDR_TAIL_RE
    parts.append(num_re)
    return re.compile("".join(parts))


def _compile_flexible_literal_pattern(raw_text: str) -> re.Pattern[str]:
    """
    @title literal の全角/半角・大文字/小文字の表記揺れ吸収パターン生成
    @description 英数字・基本記号を全角/半角・大文字/小文字のいずれでも一致する正規表現へ展開する。
    """
    norm = unicodedata.normalize("NFKC", raw_text)
    parts: list[str] = []
    for ch in norm:
        code = ord(ch)
        if "a" <= ch.lower() <= "z":
            lo = ch.lower()
            up = ch.upper()
            fw_lo = chr(ord(lo) + 0xFEE0)
            fw_up = chr(ord(up) + 0xFEE0)
            parts.append(f"[{lo}{up}{fw_lo}{fw_up}]")
        elif "0" <= ch <= "9":
            parts.append(f"[{ch}{chr(code + 0xFEE0)}]")
        elif 0x21 <= code <= 0x7E:
            parts.append(f"[{re.escape(ch)}{re.escape(chr(code + 0xFEE0))}]")
        elif ch.isspace():
            parts.append(r"[\s　]+")
        else:
            parts.append(re.escape(ch))
    return re.compile("".join(parts))


def _compile_phone_pattern(raw_phone: str) -> re.Pattern[str] | None:
    """
    @title 日本語電話番号の表記揺れ吸収パターン生成
    @description ハイフン有無・全角数字・+81 国際表記（例: +81-90-1234-5678）をすべて吸収する。
    """
    norm = unicodedata.normalize("NFKC", raw_phone)
    digits = re.sub(r"\D", "", norm)
    if digits.startswith("81") and len(digits) >= 11:
        digits = "0" + digits[2:]
    if len(digits) < 9:
        return None
    sep = r"[-−ー―‐–\s　()]*"
    body_local = sep.join(f"[{d}{chr(ord(d) + 0xFEE0)}]" for d in digits)
    if digits.startswith("0"):
        body_intl = r"(?:\+|＋)?[8８][1１]" + sep + sep.join(f"[{d}{chr(ord(d) + 0xFEE0)}]" for d in digits[1:])
        return re.compile(f"(?:{body_local}|{body_intl})")
    return re.compile(body_local)


class SecureTagger:
    """
    @title 機械的セキュアタグ化エンジン
    @description 組み込み正規表現 + tags.json のカスタム辞書（住所・電話・英数揺れ自動吸収含む）でタグ化する。
    """

    def __init__(
        self,
        tags_path: Path | None = None,
        mode: str = "one_way",
        enable_builtin_patterns: bool = True,
    ) -> None:
        self.tags_path = tags_path
        self.enable_builtin_patterns = enable_builtin_patterns
        self.vault = SecureTagVault(mode=mode)
        self._custom_entries: list[tuple[str, str]] = []
        self._custom_patterns: list[tuple[re.Pattern[str], str]] = []
        self._decryptable_tags: dict[str, str] = {}
        self._tags_mtime: float = 0.0
        self._reload_custom_tags()

    def _reload_custom_tags(self) -> None:
        """tags.json が更新されていれば自動で再読み込みする（再起動不要）。"""
        if not self.tags_path or not self.tags_path.is_file():
            self._custom_entries = []
            self._custom_patterns = []
            self._decryptable_tags = {}
            return
        mtime = self.tags_path.stat().st_mtime
        if mtime == self._tags_mtime and (self._custom_entries or self._custom_patterns):
            return
        try:
            data = json.loads(self.tags_path.read_text(encoding="utf-8")) or {}
            entries = data.get("entries") or []
            parsed: list[tuple[str, str]] = []
            pats: list[tuple[re.Pattern[str], str]] = []
            decryptable: dict[str, str] = {}
            doc_scheme = str(data.get("encryption") or "")
            for item in entries:
                if not isinstance(item, dict):
                    continue
                # OS 共通暗号化エントリ (protected_b64) を優先し、互換のため平文 literal もフォールバック読込
                enc_b64 = str(item.get("protected_b64") or "").strip()
                item_scheme = str(item.get("scheme") or doc_scheme)
                lit = decrypt_secret(enc_b64, scheme=item_scheme) if enc_b64 else str(item.get("literal") or "").strip()
                tag = str(item.get("tag") or "").strip()
                etype = str(item.get("type") or "literal").strip().lower()
                if lit and tag:
                    parsed.append((lit, tag))
                    # ツール引数展開の許可フラグ（未指定時は address のみ既定許可、パスワード等は不許可）
                    raw_allow = item.get("allow_tool_decrypt")
                    allow_decrypt = bool(raw_allow) if isinstance(raw_allow, bool) else (etype == "address")
                    if allow_decrypt:
                        decryptable[tag] = lit
                    if etype == "address":
                        pat = _compile_address_pattern(lit)
                        if pat is not None:
                            pats.append((pat, tag))
                    elif etype == "phone":
                        pat = _compile_phone_pattern(lit)
                        if pat is not None:
                            pats.append((pat, tag))
                    else:
                        pats.append((_compile_flexible_literal_pattern(lit), tag))
            # 長い文字列から先に置換して部分一致の食い違いを防ぐ
            parsed.sort(key=lambda x: len(x[0]), reverse=True)
            self._custom_entries = parsed
            self._custom_patterns = pats
            self._decryptable_tags = decryptable
            self._tags_mtime = mtime
        except Exception as exc:
            # 読込失敗時は既存のインメモリ辞書を保持し、カスタム保護が全停止しないようにする
            print(f"[secure-tags] failed to reload {self.tags_path} ({exc}); keeping previous cache", flush=True)

    def list_known_tag_names(self) -> list[str]:
        """Stage 1 で使用する既知タグ名（組み込み＋tags.json登録済み）の一覧のみを返す。"""
        self._reload_custom_tags()
        names = list(BUILTIN_KNOWN_TAGS)
        for _, tag in self._custom_entries:
            if tag not in names:
                names.append(tag)
        return names

    def list_decryptable_tag_names(self) -> list[str]:
        """ツール実行時に展開許可されているタグ名の一覧のみを返す（実値は絶対に返さない）。"""
        self._reload_custom_tags()
        return list(self._decryptable_tags.keys())

    def decrypt_tool_calls(
        self,
        tool_calls: list[dict[str, Any]],
        tool_allowlist: list[str] | None = None,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """
        @title ツール呼び出し引数内の許可済みセキュアタグをローカル実行直前に展開
        @description allow_tool_decrypt が有効なタグのみ、1パス正規表現で連鎖展開を防ぎつつ
                     JSON 構造を壊さず安全に置換する。tool_allowlist が指定されている場合は
                     一致するツール名のみ展開する。
        @param tool_calls OpenAI 互換の tool_calls 配列
        @param tool_allowlist 展開を許可するツール名リスト（空または None なら全ツール対象）
        @returns (展開済み tool_calls, 展開されたタグ名一覧)
        """
        self._reload_custom_tags()
        if not tool_calls or not self._decryptable_tags:
            return tool_calls, []

        allowed_tools = {str(t).strip().lower() for t in (tool_allowlist or []) if str(t).strip()}
        ordered_tags = sorted(self._decryptable_tags.keys(), key=len, reverse=True)
        tag_union_re = re.compile("|".join(re.escape(t) for t in ordered_tags))
        expanded: list[str] = []

        def _replace_str(s: str) -> str:
            def _sub(m: re.Match[str]) -> str:
                t = m.group(0)
                if t not in expanded:
                    expanded.append(t)
                return self._decryptable_tags[t]
            return tag_union_re.sub(_sub, s)

        def _walk_json(obj: Any) -> Any:
            if isinstance(obj, str):
                return _replace_str(obj)
            if isinstance(obj, list):
                return [_walk_json(x) for x in obj]
            if isinstance(obj, dict):
                return {k: _walk_json(v) for k, v in obj.items()}
            return obj

        out_calls: list[dict[str, Any]] = []
        for tc in tool_calls:
            if not isinstance(tc, dict):
                out_calls.append(tc)
                continue
            cloned = dict(tc)
            fn = cloned.get("function")
            if isinstance(fn, dict):
                fn_name = str(fn.get("name") or "").strip().lower()
                if allowed_tools and fn_name not in allowed_tools:
                    out_calls.append(cloned)
                    continue
                fn_copy = dict(fn)
                raw_args = fn_copy.get("arguments")
                if isinstance(raw_args, str) and raw_args:
                    try:
                        parsed_args = json.loads(raw_args)
                        replaced_args = _walk_json(parsed_args)
                        fn_copy["arguments"] = json.dumps(replaced_args, ensure_ascii=False)
                    except Exception:
                        # JSON パース失敗時は生文字列置換を行わず安全側へ倒す（JSON破壊・インジェクション防止）
                        print(f"[secure-tags] skip tool decrypt due to non-JSON arguments in {fn_name}", flush=True)
                elif isinstance(raw_args, dict):
                    fn_copy["arguments"] = _walk_json(raw_args)
                cloned["function"] = fn_copy
            out_calls.append(cloned)
        return out_calls, expanded

    def tag_text(self, text: str, _skip_reload: bool = False) -> TagResult:
        """
        @title テキストのセキュアタグ化
        @description カスタム辞書 -> 表記揺れパターン -> 組み込み正規表現 -> カード番号(Luhn) の順で置換する。
        @param text 入力テキスト
        @returns TagResult (置換後テキストと適用されたタグ名一覧)
        """
        if not text:
            return TagResult(text="", applied_tags=[])

        if not _skip_reload:
            self._reload_custom_tags()
        out = text
        applied: list[str] = []

        for lit, tag in self._custom_entries:
            if lit in out:
                self.vault.record(tag, lit)
                out = out.replace(lit, tag)
                applied.append(tag)

        for pat, tag in self._custom_patterns:
            new_out, count = pat.subn(tag, out)
            if count > 0:
                out = new_out
                applied.append(tag)

        if self.enable_builtin_patterns:
            for _, pat, repl in _BUILTIN_PATTERNS:
                new_out, count = pat.subn(repl, out)
                if count > 0:
                    out = new_out
                    m_tag = re.search(r"<[^>]+>", repl)
                    applied.append(m_tag.group(0) if m_tag else repl)

            def _card_repl(m: re.Match[str]) -> str:
                digits = re.sub(r"\D", "", unicodedata.normalize("NFKC", m.group(0)))
                if _luhn_ok(digits):
                    self.vault.record("<カード番号>", m.group(0))
                    applied.append("<カード番号>")
                    return "<カード番号>"
                return m.group(0)

            out = _CARD_CANDIDATE_RE.sub(_card_repl, out)
        return TagResult(text=out, applied_tags=applied)

    def tag_messages(self, messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
        """OpenAI messages 配列全体を再帰的にセキュアタグ化する（画像base64等は除外）。"""
        self._reload_custom_tags()
        all_tags: list[str] = []

        def _walk(obj: Any) -> Any:
            if isinstance(obj, str):
                res = self.tag_text(obj, _skip_reload=True)
                all_tags.extend(res.applied_tags)
                return res.text
            if isinstance(obj, list):
                return [_walk(x) for x in obj]
            if isinstance(obj, dict):
                out_d: dict[str, Any] = {}
                for k, v in obj.items():
                    if k in _SKIP_DICT_KEYS:
                        out_d[k] = v
                    elif k == "url" and isinstance(v, str) and v.startswith("data:"):
                        # data:image/png;base64,... はそのまま維持
                        out_d[k] = v
                    elif k == "arguments" and isinstance(v, str) and v.lstrip().startswith(("{", "[")):
                        # JSON エスケープ (\uXXXX や \\) された引数もデコードして確実に再マスクする
                        try:
                            parsed = json.loads(v)
                            out_d[k] = json.dumps(_walk(parsed), ensure_ascii=False)
                        except Exception:
                            out_d[k] = _walk(v)
                    else:
                        out_d[k] = _walk(v)
                return out_d
            return obj

        return _walk(messages), list(dict.fromkeys(all_tags))
