"""
@title Stage 4d: Anthropic (Claude) ネイティブバックエンド (anthropic_backend.py)
@description OpenAI 互換 messages / tools を Anthropic Messages API (/v1/messages) 形式へ変換し、
             x-api-key ヘッダで呼び出して統一レスポンス辞書へ戻す。
             エラー時は API キー文字列をマスクして漏洩を防ぐ。
"""

from __future__ import annotations

import json
import os
from typing import Any

import httpx

ANTHROPIC_DEFAULT_BASE = "https://api.anthropic.com"
ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_MAX_TOKENS = 4096


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for it in content:
            if isinstance(it, dict) and it.get("type") == "text":
                parts.append(str(it.get("text") or ""))
        return "\n".join(p for p in parts if p)
    return ""


def _convert_messages(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """OpenAI messages を Anthropic (system, messages) 形式へ変換する。"""
    system_parts: list[str] = []
    out: list[dict[str, Any]] = []

    def _append_msg(role: str, blocks: list[dict[str, Any]]) -> None:
        if not blocks:
            return
        # Anthropic API は同一ロールの連続を禁止するため直前と同ロールなら結合する
        if out and out[-1]["role"] == role:
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": blocks})

    for msg in messages:
        role = str(msg.get("role") or "")
        if role == "system":
            txt = _extract_text(msg.get("content")).strip()
            if txt:
                system_parts.append(txt)
            continue

        if role == "user":
            txt = _extract_text(msg.get("content")).strip()
            if txt:
                _append_msg("user", [{"type": "text", "text": txt}])
            continue

        if role == "assistant":
            blocks: list[dict[str, Any]] = []
            txt = _extract_text(msg.get("content")).strip()
            if txt:
                blocks.append({"type": "text", "text": txt})
            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                raw_args = fn.get("arguments") or "{}"
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                except Exception:
                    parsed_args = {}
                blocks.append({
                    "type": "tool_use",
                    "id": str(tc.get("id") or "toolu_0"),
                    "name": str(fn.get("name") or ""),
                    "input": parsed_args if isinstance(parsed_args, dict) else {},
                })
            _append_msg("assistant", blocks)
            continue

        if role == "tool":
            tool_id = str(msg.get("tool_call_id") or "toolu_0")
            txt = _extract_text(msg.get("content"))
            _append_msg("user", [{
                "type": "tool_result",
                "tool_use_id": tool_id,
                "content": txt,
            }])

    # 先頭は必ず user ロールにする
    if not out or out[0]["role"] != "user":
        out.insert(0, {"role": "user", "content": [{"type": "text", "text": "続けてください。"}]})

    return "\n\n".join(system_parts), out


def _convert_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """OpenAI tools 配列を Anthropic tools 形式へ変換する。"""
    if not tools:
        return []
    out: list[dict[str, Any]] = []
    for t in tools:
        if not isinstance(t, dict) or t.get("type") != "function":
            continue
        fn = t.get("function") or {}
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        schema = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {"type": "object", "properties": {}}
        out.append({
            "name": name,
            "description": str(fn.get("description") or ""),
            "input_schema": schema,
        })
    return out


async def call_anthropic(
    backend_cfg: dict[str, Any],
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    resolved_api_key: str = "",
) -> dict[str, Any]:
    """
    @title Anthropic Messages API 呼び出し
    @description 設定と暗号化保管庫（または環境変数 ANTHROPIC_API_KEY）のキーで Claude を呼び出す。
    @param backend_cfg router.json のバックエンド設定
    @param messages セキュアタグ化・PII検査通過済みの OpenAI messages
    @param tools OpenAI tools 配列
    @param resolved_api_key 解決済み API キー
    @returns 統一レスポンス辞書
    """
    api_key = resolved_api_key.strip()
    if not api_key:
        key_env = str(backend_cfg.get("api_key_env") or "ANTHROPIC_API_KEY").strip()
        api_key = os.environ.get(key_env, "").strip()
    if not api_key:
        raise RuntimeError("Anthropic API キーが未設定です。設定画面で暗号化保存してください。")

    base_url = str(backend_cfg.get("base_url") or ANTHROPIC_DEFAULT_BASE).rstrip("/")
    model = str(backend_cfg.get("model") or "claude-sonnet-4-20250514").strip()
    max_tokens = int(backend_cfg.get("max_tokens") or DEFAULT_MAX_TOKENS)
    timeout_sec = float(backend_cfg.get("timeout_sec") or 120.0)

    system_text, anth_messages = _convert_messages(messages)
    anth_tools = _convert_tools(tools)

    payload: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": anth_messages,
    }
    if system_text:
        payload["system"] = system_text
    if anth_tools:
        payload["tools"] = anth_tools

    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "x-api-key": api_key,
        "anthropic-version": ANTHROPIC_VERSION,
    }

    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_sec)) as client:
        resp = await client.post(f"{base_url}/v1/messages", json=payload, headers=headers)
        if resp.status_code >= 400:
            detail = resp.text[:300].replace(api_key, "***")
            raise RuntimeError(f"Anthropic API HTTP {resp.status_code}: {detail}")
        data = resp.json()

    text_parts: list[str] = []
    thinking_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []

    for block in data.get("content") or []:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text" and isinstance(block.get("text"), str):
            text_parts.append(block["text"])
        elif btype == "thinking" and isinstance(block.get("thinking"), str):
            thinking_parts.append(block["thinking"])
        elif btype == "tool_use":
            tool_calls.append({
                "id": str(block.get("id") or "toolu_0"),
                "type": "function",
                "function": {
                    "name": str(block.get("name") or ""),
                    "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                },
            })

    stop_reason = str(data.get("stop_reason") or "end_turn")
    finish_reason = "tool_calls" if (stop_reason == "tool_use" or tool_calls) else "stop"

    return {
        "content": "\n".join(text_parts).strip(),
        "reasoning": "\n\n".join(thinking_parts).strip(),
        "tool_calls": tool_calls,
        "finish_reason": finish_reason,
        "model": str(data.get("model") or model),
    }
