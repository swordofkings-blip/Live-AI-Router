"""
@title Stage 5: Irodori-TTS (<say>) オン／オフ切替モジュール (irodori_say.py)
@description router.yaml の irodori_tts.enabled に応じて、
             回答末尾の <say>...</say> を抽出して Irodori プレイヤーへ非同期送信する。
             enabled=false の場合は音声送信を行わず、タグのみクリーンに除去する。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import re
import urllib.request
from typing import Any

_SAY_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="router-irodori-say")

# 回答末尾付近の独立した <say>...</say> を抽出（末尾に #prompt: ボタン行や空白が続いても許容）
_TAIL_SAY_RE = re.compile(
    r'\s*<say(?:\s+voice=["\']?([a-zA-Z0-9_-]+)["\']?)?\s*>((?:(?!</?say\b).)*?)</say>([\s\S]{0,200})$',
    re.IGNORECASE,
)
_CODE_FENCE_RE = re.compile(r"(```[\s\S]*?```)", re.MULTILINE)
_ANY_SAY_TAG_RE = re.compile(
    r'\s*<say(?:\s+voice=["\']?[a-zA-Z0-9_-]+["\']?)?\s*>((?:(?!</?say\b).)*?)</say>\s*',
    re.DOTALL | re.IGNORECASE,
)
_ORPHAN_SAY_TAG_RE = re.compile(r"</?say(?:\s+[^>]*)?>", re.IGNORECASE)
_TRAILING_VOICE_QUOTE_RE = re.compile(r"(?:\s*\n+\s*>\s*🔊[^\n]*)+$", re.MULTILINE)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_RAW_URL_RE = re.compile(r"https?://\S+")
MAX_SAY_CHARS = 240

# Hermes 等の裏処理（メモリ振り返り・タイトル生成・要約圧縮・検索要約）で勝手に音声発火・Session Buffer 汚染するのを防ぐ判定キーワード
_BG_PROMPT_MARKERS = (
    "review the conversation",
    "self-improvement",
    "nothing to save",
    "generate a short title",
    "generate a concise title",
    "session title",
    "you name chat sessions",
    "never answer the message. name it",
    'reply with json only: {"title"',
    "summarize the conversation",
    "conversation summary",
    "concise summary of",
    "structured summary",
    "context compaction",
    "memory review",
    "skill review",
    "background review",
    "worth saving to memory",
)


# Hermes の裏レビュー (background_review) にのみ渡されるツールホワイトリスト
_BG_REVIEW_TOOL_NAMES = {"memory", "skill_manage", "skill_view", "skills_list", "rag_memory"}


def _msg_text_head(content: Any, limit: int = 600) -> str:
    if isinstance(content, str):
        return content[:limit].lower()
    if isinstance(content, list):
        parts = [
            str(it.get("text") or "")
            for it in content
            if isinstance(it, dict) and it.get("type") == "text"
        ]
        return "\n".join(parts)[:limit].lower()
    return ""


def is_background_request(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    stream: bool = True,
    max_tokens: int | None = None,
    response_format: Any = None,
) -> bool:
    """メモリ振り返り・タイトル生成・要約などの裏処理リクエストかどうかを構造＋文言で判定する。"""
    # 0. response_format (json_schema / json_object) 指定はタイトル生成等の構造化裏処理
    if isinstance(response_format, dict) and str(response_format.get("type") or "").lower() in ("json_schema", "json_object"):
        return True
    # 1. 極端に小さい max_tokens（タイトル・ラベル生成など。非ストリーミングかつツール無しなら512以下も裏処理扱い）
    if max_tokens is not None:
        try:
            mt = int(max_tokens)
            if 0 < mt <= 256:
                return True
            if 0 < mt <= 512 and not stream and not tools:
                return True
        except Exception:
            pass
    # 2. ツールが記憶・スキル管理系のみに制限されている場合（Hermes background_review フォーク）
    if tools:
        tool_names: set[str] = set()
        for t in tools:
            if isinstance(t, dict):
                fn = t.get("function") or {}
                name = str(fn.get("name") or t.get("name") or "").strip()
                if name:
                    tool_names.add(name)
        if tool_names and tool_names.issubset(_BG_REVIEW_TOOL_NAMES):
            return True

    if not messages:
        return False
    # 3. 直近の user メッセージおよび system メッセージ先頭のキーワード確認（str / list 両対応）
    check_texts: list[str] = []
    if messages[0].get("role") == "system":
        s_txt = _msg_text_head(messages[0].get("content"))
        if s_txt:
            check_texts.append(s_txt)
    for m in reversed(messages):
        if m.get("role") == "user":
            u_txt = _msg_text_head(m.get("content"))
            if u_txt:
                check_texts.append(u_txt)
            break
    joined = "\n".join(check_texts)
    return any(marker in joined for marker in _BG_PROMPT_MARKERS)


def say_system_instruction(cfg: dict[str, Any]) -> str:
    """Irodori TTS が有効な時だけシステムプロンプトへ添える <say> 指示を返す。"""
    if not cfg.get("enabled", False):
        return ""
    return (
        "[VOICE NOTIFY] ユーザーへの最終回答の末尾に、声で知らせる必要がある場合のみ短いひとこと"
        "（1〜2文、英単語はカタカナ、絵文字で感情可）を <say>...</say> で添えること。"
        "ツール失敗・未完了のまま完了と喋らないこと。発話不要なら付けなくてよい。"
    )


def _strip_stray_say_tags(text: str) -> str:
    """コードブロック外に残留した生 <say> タグをすべて除去する。"""
    if not text or "<say" not in text.lower() and "</say>" not in text.lower():
        return text
    segments = _CODE_FENCE_RE.split(text)
    out: list[str] = []
    for idx, seg in enumerate(segments):
        if idx % 2 == 1:
            out.append(seg)
            continue
        cleaned = _ANY_SAY_TAG_RE.sub("\n", seg)
        cleaned = _ORPHAN_SAY_TAG_RE.sub("", cleaned)
        out.append(cleaned)
    return re.sub(r"\n{3,}", "\n\n", "".join(out)).strip()


def _strip_trailing_voice_quotes(text: str) -> str:
    """モデルが過去履歴を模倣して本文末尾に自書した `> 🔊 ...` 行を除去する。"""
    if not text or "🔊" not in text:
        return text
    return _TRAILING_VOICE_QUOTE_RE.sub("", text.rstrip()).rstrip()


def _clean_spoken_text(raw: str) -> str:
    """音声読み上げ用テキストからタグ・Markdown記号・URLを除去して整形する。"""
    if not raw:
        return ""
    s = _ORPHAN_SAY_TAG_RE.sub("", re.sub(r"</?think>", "", raw, flags=re.IGNORECASE))
    s = _MD_LINK_RE.sub(r"\1", s)
    s = _RAW_URL_RE.sub("", s)
    s = re.sub(r"[`*_#<>]+", "", s)
    s = " ".join(s.split()).strip()
    if s in ("...", "…", "・・・"):
        return ""
    return s


def _dispatch_say_async(spoken: str, cfg: dict[str, Any], req_voice: str = "") -> None:
    default_voice = str(cfg.get("voice") or "hermes")
    allowed = set(cfg.get("allowed_voices") or [default_voice])
    v = (req_voice or "").strip().lower()
    use_voice = v if v in allowed else default_voice
    say_url = str(cfg.get("say_url") or "http://127.0.0.1:18081/say")
    timeout_sec = float(cfg.get("timeout_sec") or 2.0)

    if not spoken or not say_url.lower().startswith(("http://", "https://")):
        return
    clipped = spoken[:MAX_SAY_CHARS] + ("。" if len(spoken) > MAX_SAY_CHARS else "")

    def _worker() -> None:
        try:
            payload = json.dumps({"text": clipped, "voice": use_voice}, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                say_url,
                data=payload,
                headers={"Content-Type": "application/json; charset=utf-8"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                resp.read()
        except Exception as exc:
            print(f"[irodori-say] skip ({exc})", flush=True)

    _SAY_EXECUTOR.submit(_worker)


def speak_and_format_say(
    body: str,
    spoken: str,
    cfg: dict[str, Any],
    *,
    suppress_speech: bool = False,
    req_voice: str = "",
) -> str:
    """
    @title 構造化 say テキストの整形・非同期再生・表示引用付与
    @description Live API 等の構造化フィールドから受け取った say をサニタイズし、
                 enabled=true かつ suppress_speech=false の時のみ Irodori (/say) へ送信する。
    @param body 表示用の回答本文
    @param spoken 読み上げ候補の短文（空文字なら無音）
    @param cfg router.json の irodori_tts セクション
    @param suppress_speech True の場合は発話しない
    @param req_voice 明示ボイス名（任意）
    @returns ユーザー表示用の整形済みテキスト
    """
    clean_body = _strip_trailing_voice_quotes(_strip_stray_say_tags(body or ""))
    clean_spoken = _clean_spoken_text(spoken or "")

    # passthrough モード時はルーターで音声発火せず、Hermes (irodori-notify) が拾えるよう <say> タグのまま返す
    if str(cfg.get("mode") or "").strip().lower() == "passthrough":
        if suppress_speech or not clean_spoken or clean_body.lstrip().startswith(("Self-improvement review", "Nothing to save", "Skipped:")):
            return clean_body or (body or "").strip()
        voice_attr = f' voice="{req_voice}"' if req_voice else ""
        return (
            f"{clean_body}\n\n<say{voice_attr}>{clean_spoken}</say>"
            if clean_body
            else f"<say{voice_attr}>{clean_spoken}</say>"
        )

    enabled = bool(cfg.get("enabled", False)) and not suppress_speech
    if clean_body.lstrip().startswith(("Self-improvement review", "Nothing to save", "Skipped:")):
        enabled = False
    if not enabled or not clean_spoken:
        return clean_body or (body or "").strip()

    _dispatch_say_async(clean_spoken, cfg, req_voice=req_voice)
    if cfg.get("show_spoken_quote", True):
        return f"{clean_body}\n\n> 🔊 {clean_spoken}" if clean_body else f"> 🔊 {clean_spoken}"
    return clean_body


def process_say_output(text: str, cfg: dict[str, Any], suppress_speech: bool = False) -> str:
    """
    @title <say> タグの抽出・表示整形・非同期再生
    @description enabled=true かつ suppress_speech=false なら Irodori (/say) へ非同期送信し、表示用テキストを返す。
                 無効時や裏処理時は音声送信せず、コードブロック外の残留タグもクリーンに除去する。
    @param text モデルからの最終回答テキスト
    @param cfg router.json の irodori_tts セクション
    @param suppress_speech True の場合は発話せずタグのみ除去する（裏処理抑止用）
    @returns ユーザー表示用の整形済みテキスト
    """
    if not text:
        return text

    # passthrough モード時はルーターで音声発火せず、通常応答の <say> をそのまま Hermes へ渡す（裏処理時のみ除去）
    if str(cfg.get("mode") or "").strip().lower() == "passthrough":
        if suppress_speech:
            return _strip_trailing_voice_quotes(_strip_stray_say_tags(text))
        return text.strip()

    match = _TAIL_SAY_RE.search(text)
    if not match:
        cleaned = _strip_stray_say_tags(text)
        # 万一モデルが `> 🔊 ...` を連続出力した場合も最後の1行に正規化せず重複だけ潰す
        lines = cleaned.splitlines()
        deduped: list[str] = []
        prev_voice = ""
        for ln in lines:
            st = ln.strip()
            if st.startswith("> 🔊"):
                if st == prev_voice:
                    continue
                prev_voice = st
            elif st:
                prev_voice = ""
            deduped.append(ln)
        return re.sub(r"\n{3,}", "\n\n", "\n".join(deduped)).strip()

    trailing = (match.group(3) or "").strip()
    # コードブロック内の解説例（後ろに ``` がある等）は発話せず、ブロック外の残留タグのみ除去する
    if "```" in trailing:
        return _strip_stray_say_tags(text)

    before = text[: match.start()].rstrip()
    body = f"{before}\n\n{trailing}".strip() if trailing else before
    req_voice = (match.group(1) or "").strip().lower()
    spoken = match.group(2) or ""
    return speak_and_format_say(body, spoken, cfg, suppress_speech=suppress_speech, req_voice=req_voice)
