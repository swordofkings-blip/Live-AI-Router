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
MAX_SAY_CHARS = 240

# Hermes 等の裏処理（メモリ振り返り・タイトル生成・要約圧縮）で勝手に音声発火するのを防ぐ判定キーワード
_BG_PROMPT_MARKERS = (
    "review the conversation",
    "self-improvement",
    "nothing to save",
    "generate a short title",
    "generate a concise title",
    "session title",
    "summarize the conversation",
    "conversation summary",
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
) -> bool:
    """メモリ振り返り・タイトル生成・要約などの裏処理リクエストかどうかを構造＋文言で判定する。"""
    # 1. 極端に小さい max_tokens（タイトル・ラベル生成など）
    if max_tokens is not None:
        try:
            if 0 < int(max_tokens) <= 256:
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
        "[VOICE NOTIFY] ユーザーへの最終回答の末尾に、完了を知らせる短いひとこと"
        "（1〜2文、英単語はカタカナ、絵文字で感情可）を <say>...</say> で添えること。"
    )


def process_say_output(text: str, cfg: dict[str, Any], suppress_speech: bool = False) -> str:
    """
    @title <say> タグの抽出・表示整形・非同期再生
    @description enabled=true かつ suppress_speech=false なら Irodori (/say) へ非同期送信し、表示用テキストを返す。
                 無効時や裏処理時は音声送信せず、タグのみ除去する。
    @param text モデルからの最終回答テキスト
    @param cfg router.json の irodori_tts セクション
    @param suppress_speech True の場合は発話せずタグのみ除去する（裏処理抑止用）
    @returns ユーザー表示用の整形済みテキスト
    """
    if not text:
        return text

    match = _TAIL_SAY_RE.search(text)
    if not match:
        return text

    trailing = (match.group(3) or "").strip()
    # コードブロック内の解説例（後ろに ``` がある等）は誤爆を避けるためスキップ
    if "```" in trailing:
        return text

    before = text[: match.start()].rstrip()
    body = f"{before}\n\n{trailing}".strip() if trailing else before
    spoken = " ".join((match.group(2) or "").split()).strip()

    enabled = bool(cfg.get("enabled", False)) and not suppress_speech
    if body.lstrip().startswith(("Self-improvement review", "Nothing to save", "Skipped:")):
        enabled = False
    if not enabled:
        return body or text.strip()

    default_voice = str(cfg.get("voice") or "hermes")
    allowed = set(cfg.get("allowed_voices") or [default_voice])
    req_voice = (match.group(1) or "").strip().lower()
    use_voice = req_voice if req_voice in allowed else default_voice
    say_url = str(cfg.get("say_url") or "http://127.0.0.1:18081/say")
    timeout_sec = float(cfg.get("timeout_sec") or 2.0)

    if spoken and say_url.lower().startswith(("http://", "https://")):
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

    if spoken and cfg.get("show_spoken_quote", True):
        return f"{body}\n\n> 🔊 {spoken}" if body else f"> 🔊 {spoken}"
    return body or text.strip()
