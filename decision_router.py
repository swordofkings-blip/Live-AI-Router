"""
@title Stage 3: Google Decisions API 交通整理ルーター (decision_router.py)
@description router.yaml の routing_instructions / backend_criteria に従って
             ツール要否・振り先 AI バックエンド（Live API / 任意の OpenAI 互換 AI）・
             思考レベル・破壊的操作リスクを 1 リクエスト並列判定する。
             API エラー・タイムアウト時は None を返して既定バックエンドへフェイルオープンする。
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import time
from typing import Any

import httpx

DECISIONS_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
MAX_ROUTER_INPUT_CHARS = 2000
_MEMORY_CONTEXT_RE = re.compile(r"<memory-context\b[^>]*>[\s\S]*?</memory-context>", re.IGNORECASE)

_http_client: httpx.AsyncClient | None = None


def _get_client(timeout_sec: float) -> httpx.AsyncClient:
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_sec),
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
        )
    return _http_client


@dataclass
class TrafficDecision:
    """交通整理ルーターの判定結果。"""

    target_backend: str
    backend_conf: float
    needs_tool_prob: float
    thinking_level: str
    think_conf: float
    destructive_prob: float
    elapsed_ms: int
    hint_line: str


def _extract_last_user_text(messages: list[dict[str, Any]]) -> str:
    """直近の通常ユーザー発話テキストを取り出す（ツール結果返却ターンは対象外）。"""
    if not messages:
        return ""
    last = messages[-1]
    if last.get("role") != "user":
        return ""
    content = last.get("content")
    if isinstance(content, str):
        raw = content
    elif isinstance(content, list):
        parts = [
            str(it.get("text") or "").strip()
            for it in content
            if isinstance(it, dict) and it.get("type") == "text"
        ]
        raw = "\n".join(p for p in parts if p)
    else:
        return ""
    cleaned = _MEMORY_CONTEXT_RE.sub("", raw).strip()
    return cleaned[:MAX_ROUTER_INPUT_CHARS]


async def decide_route(
    api_key: str,
    messages: list[dict[str, Any]],
    router_cfg: dict[str, Any],
    available_backends: list[str],
) -> TrafficDecision | None:
    """
    @title Decisions API による交通整理判定（フェイルオープン）
    @description 設定ファイルで定義されたバックエンド候補と判定プロンプトを使って振り分け先を決定する。
    @param api_key Google API キー
    @param messages セキュアタグ化＋PII検査通過済みの OpenAI messages
    @param router_cfg router.yaml の decision_router セクション
    @param available_backends router.yaml の backends に定義されている有効バックエンド名一覧
    @returns TrafficDecision または None（スキップ時）
    """
    if not router_cfg.get("enabled", True) or not api_key:
        return None

    user_text = _extract_last_user_text(messages)
    if not user_text:
        return None

    default_backend = str(router_cfg.get("default_backend") or (available_backends[0] if available_backends else "live"))
    timeout_sec = float(router_cfg.get("timeout_sec") or 2.5)
    model_name = str(router_cfg.get("model") or "gemini-decision-1")

    questions: dict[str, Any] = {
        "needs_tool": {
            "type": "noul",
            "instructions": (
                "この発話に応答するために外部ツール実行（ファイル読込・コマンド・検索・メモリ/スキル保存など）が必要か？"
                "単なる雑談・一般知識で答えられるなら偽。"
            ),
        },
        "thinking_level": {
            "type": "choice",
            "instructions": "この発話に対する適切な思考の深さを選んでください。",
            "criteria": {
                "none": "挨拶・短い相槌・単純な一言返答。",
                "low": "通常の質問・単純な1ツール操作。",
                "high": "複数条件の比較・コードレビュー・設計判断・複雑なツール選択が必要。",
            },
        },
        "destructive_risk": {
            "type": "noul",
            "instructions": "ファイル削除・設定リセット・データ消去など事前確認が必要な破壊的操作を求めているか？",
        },
    }

    # 複数バックエンドが定義されている時だけ backend 選択質問を追加（Live のみ構成でも綺麗に動く）
    raw_criteria = router_cfg.get("backend_criteria") or {}
    active_criteria = {
        k: str(v) for k, v in raw_criteria.items() if k in available_backends and str(v).strip()
    }
    if len(active_criteria) >= 2:
        questions["target_backend"] = {
            "type": "choice",
            "instructions": str(
                router_cfg.get("routing_instructions")
                or "このユーザー発話を最も適切に処理できるバックエンドを選んでください。"
            ),
            "criteria": active_criteria,
        }

    payload = {
        "model": model_name,
        "input": f"ユーザー発話:\n{user_text}",
        "questions": questions,
    }

    t0 = time.perf_counter()
    try:
        client = _get_client(timeout_sec)
        resp = await client.post(
            DECISIONS_URL,
            json=payload,
            headers={
                "x-goog-api-key": api_key,
                "Content-Type": "application/json; charset=utf-8",
            },
        )
        if resp.status_code != 200:
            print(f"[decision-router] skip (HTTP {resp.status_code}) -> default={default_backend}", flush=True)
            return None
        data = resp.json()
    except Exception as exc:
        print(f"[decision-router] skip ({type(exc).__name__}: {exc}) -> default={default_backend}", flush=True)
        return None

    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    ans = data.get("answers") or {}

    if "target_backend" in ans:
        tb = ans["target_backend"] or {}
        chosen = str(tb.get("choice") or default_backend)
        backend_conf = float(tb.get("confidence") or 0.0)
        if chosen not in available_backends:
            chosen = default_backend
    else:
        chosen = default_backend
        backend_conf = 1.0

    needs_tool_prob = float((ans.get("needs_tool") or {}).get("noul") or 0.0)
    tl = ans.get("thinking_level") or {}
    thinking_level = str(tl.get("choice") or "low")
    think_conf = float(tl.get("confidence") or 0.0)
    destructive_prob = float((ans.get("destructive_risk") or {}).get("noul") or 0.0)

    hints: list[str] = []
    if needs_tool_prob < 0.25:
        hints.append("ツール不要の会話（直接簡潔に回答可）")
    elif needs_tool_prob >= 0.75:
        hints.append("ツール実行が必要（実行前に短く計画整理すること）")

    if thinking_level == "none" and think_conf >= 0.75 and needs_tool_prob < 0.25:
        hints.append("軽量応答（<think>省略可・即答）")
    elif thinking_level == "high" and think_conf >= 0.75:
        hints.append("複雑依頼（ツール前 think と <think> で慎重に検証）")

    if destructive_prob >= 0.75:
        hints.append("【安全警告】削除・破壊的操作の可能性あり。実行前に必ず対象一覧を示してユーザー許可を取ること")

    hint_line = f"[Router判定: {' / '.join(hints)}]" if hints else ""
    print(
        f"[decision-router] {elapsed_ms}ms backend={chosen}({backend_conf:.2f}) "
        f"tool={needs_tool_prob:.2f} think={thinking_level}({think_conf:.2f}) danger={destructive_prob:.2f}",
        flush=True,
    )

    return TrafficDecision(
        target_backend=chosen,
        backend_conf=backend_conf,
        needs_tool_prob=needs_tool_prob,
        thinking_level=thinking_level,
        think_conf=think_conf,
        destructive_prob=destructive_prob,
        elapsed_ms=elapsed_ms,
        hint_line=hint_line,
    )
