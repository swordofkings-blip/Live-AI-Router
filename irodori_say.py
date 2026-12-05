"""
@title Stage 5: Irodori-TTS (<say>) オン／オフ切替モジュール (irodori_say.py)
@description router.yaml の irodori_tts.enabled に応じて、
             回答末尾の <say>...</say> を抽出して Irodori プレイヤーへ非同期送信する。
             enabled=false の場合は音声送信を行わず、タグのみクリーンに除去する。
"""

from __future__ import annotations

import json
import re
import threading
import urllib.request
from typing import Any

# 回答末尾の独立した <say>...</say> のみを抽出（本文中のタグ解説を巻き込まない）
_TAIL_SAY_RE = re.compile(
    r'\s*<say(?:\s+voice=["\']?([a-zA-Z0-9_-]+)["\']?)?\s*>((?:(?!</?say\b).)*?)</say>\s*$',
    re.IGNORECASE | re.DOTALL,
)
MAX_SAY_CHARS = 240


def say_system_instruction(cfg: dict[str, Any]) -> str:
    """Irodori TTS が有効な時だけシステムプロンプトへ添える <say> 指示を返す。"""
    if not cfg.get("enabled", False):
        return ""
    return (
        "[VOICE NOTIFY] ユーザーへの最終回答の末尾に、完了を知らせる短いひとこと"
        "（1〜2文、英単語はカタカナ、絵文字で感情可）を <say>...</say> で添えること。"
    )


def process_say_output(text: str, cfg: dict[str, Any]) -> str:
    """
    @title <say> タグの抽出・表示整形・非同期再生
    @description enabled=true なら Irodori (/say) へ非同期送信し、表示用テキストを返す。
                 enabled=false なら送信せず、万一タグが混ざっていた場合だけ除去する。
    @param text モデルからの最終回答テキスト
    @param cfg router.yaml の irodori_tts セクション
    @returns ユーザー表示用の整形済みテキスト
    """
    if not text:
        return text

    match = _TAIL_SAY_RE.search(text)
    if not match:
        return text

    enabled = bool(cfg.get("enabled", False))
    body = text[: match.start()].rstrip()
    spoken = " ".join((match.group(2) or "").split()).strip()
    if not enabled:
        return body or text.strip()

    default_voice = str(cfg.get("voice") or "hermes")
    allowed = set(cfg.get("allowed_voices") or [default_voice])
    req_voice = (match.group(1) or "").strip().lower()
    use_voice = req_voice if req_voice in allowed else default_voice
    say_url = str(cfg.get("say_url") or "http://127.0.0.1:18081/say")
    timeout_sec = float(cfg.get("timeout_sec") or 2.0)

    if spoken:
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

        threading.Thread(target=_worker, name="router-irodori-say", daemon=True).start()

    if spoken and cfg.get("show_spoken_quote", True):
        return f"{body}\n\n> 🔊 {spoken}" if body else f"> 🔊 {spoken}"
    return body or text.strip()
