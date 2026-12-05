"""
@title Stage 4c: Gemini 画像生成バックエンド (gemini_image_backend.py)
@description Google API キーを使って Nano Banana (Gemini 画像生成モデル) を呼び出し、
             生成画像をローカルフォルダへ保存して Markdown 形式で返却する。
             API キーは URL クエリではなく x-goog-api-key ヘッダで送信し、ログ漏洩を防ぐ。
"""

from __future__ import annotations

import base64
from datetime import datetime
from pathlib import Path
import secrets
from typing import Any

import httpx

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"

_MIME_TO_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
}


def _extract_prompt(messages: list[dict[str, Any]]) -> str:
    """直近のユーザー発話を画像生成プロンプトとして取り出す。"""
    for msg in reversed(messages):
        if msg.get("role") != "user":
            continue
        c = msg.get("content")
        if isinstance(c, str) and c.strip():
            return c.strip()
        if isinstance(c, list):
            parts = [
                str(it.get("text") or "").strip()
                for it in c
                if isinstance(it, dict) and it.get("type") == "text"
            ]
            joined = "\n".join(p for p in parts if p).strip()
            if joined:
                return joined
    return ""


async def call_gemini_image(
    api_key: str,
    backend_cfg: dict[str, Any],
    messages: list[dict[str, Any]],
    default_output_dir: Path,
) -> dict[str, Any]:
    """
    @title Gemini 画像生成 (Nano Banana 等) 実行
    @description generateContent (responseModalities: TEXT+IMAGE) を呼び出して画像をローカル保存する。
    @param api_key Google API キー
    @param backend_cfg router.json のバックエンド設定
    @param messages セキュアタグ化・PII検査通過済みの messages
    @param default_output_dir output_dir 未指定時の保存先ディレクトリ
    @returns OpenAI 互換統一レスポンス辞書
    """
    if not api_key:
        raise RuntimeError("Google API キーが未設定です。設定画面または .env で登録してください。")

    prompt = _extract_prompt(messages)
    if not prompt:
        raise RuntimeError("画像生成プロンプトが空です。")

    model = str(backend_cfg.get("model") or "gemini-2.5-flash-image").strip()
    timeout_sec = float(backend_cfg.get("timeout_sec") or 90.0)
    raw_out = str(backend_cfg.get("output_dir") or "").strip()
    out_dir = Path(raw_out) if raw_out else default_output_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    url = f"{GEMINI_API_BASE}/{model}:generateContent"
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "x-goog-api-key": api_key,
    }
    payload: dict[str, Any] = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseModalities": ["TEXT", "IMAGE"],
        },
    }

    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_sec)) as client:
        resp = await client.post(url, json=payload, headers=headers)
        if resp.status_code >= 400:
            # エラー本文にキーが含まれないようステータスと要約のみ返す
            detail = resp.text[:300].replace(api_key, "***")
            raise RuntimeError(f"Gemini Image API HTTP {resp.status_code}: {detail}")
        data = resp.json()

    text_parts: list[str] = []
    saved_paths: list[Path] = []
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    candidates = data.get("candidates") or []
    parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
    for idx, part in enumerate(parts):
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("text"), str) and part["text"].strip():
            text_parts.append(part["text"].strip())
        inline = part.get("inlineData") or part.get("inline_data")
        if isinstance(inline, dict) and inline.get("data"):
            mime = str(inline.get("mimeType") or inline.get("mime_type") or "image/png").lower()
            ext = _MIME_TO_EXT.get(mime, ".png")
            raw_bytes = base64.b64decode(inline["data"])
            fname = f"img_{stamp}_{secrets.token_hex(3)}_{idx}{ext}"
            fpath = out_dir / fname
            fpath.write_bytes(raw_bytes)
            saved_paths.append(fpath)

    lines: list[str] = []
    if text_parts:
        lines.append("\n".join(text_parts))
    if saved_paths:
        for p in saved_paths:
            uri = p.resolve().as_uri()
            lines.append(f"![生成画像]({uri})")
            lines.append(f"- 保存先: [{p.name}]({uri}) (`{p}`)")
        lines.append("\n<say>画像を生成して保存しましたよ。</say>")
    elif not lines:
        lines.append("画像が返却されませんでした（安全フィルタまたはモデル応答を確認してください）。")

    return {
        "content": "\n".join(lines).strip(),
        "reasoning": "",
        "tool_calls": [],
        "finish_reason": "stop",
        "model": model,
    }
