"""
@title Stage 4b: 汎用 OpenAI 互換バックエンド (openai_backend.py)
@description Ollama / LM Studio / llama.cpp / OpenRouter / 他社クラウドなど、
             任意の OpenAI 互換 /v1/chat/completions エンドポイントへ転送する。
"""

from __future__ import annotations

import os
from typing import Any

import httpx


async def call_openai_compat(
    backend_cfg: dict[str, Any],
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    reasoning_effort: str | None = None,
    resolved_api_key: str = "",
) -> dict[str, Any]:
    """
    @title OpenAI 互換エンドポイント呼び出し
    @description router.json のバックエンド定義に従って /chat/completions を呼び出し、
                 統一イベント辞書 (content / reasoning / tool_calls / finish_reason) を返す。
    @param backend_cfg バックエンド設定辞書
    @param messages 送信する OpenAI messages
    @param tools OpenAI tools 配列
    @param reasoning_effort 思考強度
    @param resolved_api_key 暗号化保管庫または環境変数から解決済みの API キー
    @returns 統一レスポンス辞書
    """
    base_url = str(backend_cfg.get("base_url") or "").rstrip("/")
    if not base_url:
        raise RuntimeError("openai_compat backend requires base_url")

    model = str(backend_cfg.get("model") or "default")
    timeout_sec = float(backend_cfg.get("timeout_sec") or 120.0)
    api_key = resolved_api_key.strip() or str(backend_cfg.get("api_key") or "").strip()
    key_env = str(backend_cfg.get("api_key_env") or "").strip()
    if not api_key and key_env:
        api_key = os.environ.get(key_env, "").strip()

    headers = {"Content-Type": "application/json; charset=utf-8"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": False,
    }
    if tools:
        payload["tools"] = tools
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort

    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_sec)) as client:
        resp = await client.post(f"{base_url}/chat/completions", json=payload, headers=headers)
        if resp.status_code >= 400:
            detail = resp.text[:300]
            if api_key:
                detail = detail.replace(api_key, "***")
            raise RuntimeError(f"OpenAI-compat HTTP {resp.status_code}: {detail}")
        data = resp.json()

    choice = (data.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    return {
        "content": str(msg.get("content") or ""),
        "reasoning": str(msg.get("reasoning_content") or ""),
        "tool_calls": msg.get("tool_calls") or [],
        "finish_reason": str(choice.get("finish_reason") or "stop"),
        "model": str(data.get("model") or model),
    }
