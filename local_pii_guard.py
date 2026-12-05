"""
@title Stage 2: ローカル Qwen3Guard-Gen-4B PII 最終ガード (local_pii_guard.py)
@description Stage 1 でセキュアタグ化した後のユーザー発話をローカルの判定専用モデル
             Qwen3Guard-Gen-4B (:8087) へネイティブ形式で渡し、
             未マスクの個人情報（Categories: PII）が残っていた場合はクラウド送信を中止する。
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import time
from typing import Any

import httpx

# 判定対象に使うユーザー発話の最大文字数（高速判定を維持）
MAX_GUARD_INPUT_CHARS = 1800
# すでに Stage 1 でセキュアタグ化された <自宅の住所> 等に Guard が反応しないよう検査時のみ中立化
_MASKED_TAG_RE = re.compile(r"<[^<>\s]{1,24}>")
_SAFETY_RE = re.compile(r"Safety:\s*([A-Za-z]+)", re.IGNORECASE)
_CATEGORIES_RE = re.compile(r"Categories:\s*([^\r\n]+)", re.IGNORECASE)
# controversial/PII 判定時に「具体的な実値が含まれているか」を見分ける手がかりパターン
# （「私の住所覚えてますか？」のような実値なし質問の誤ブロックを防ぐ）
_CONCRETE_PII_SIGNAL_RE = re.compile(
    r"(?:\d{4,}|\d{2,4}[-−ー]\d{2,4}|\d{4}年\d{1,2}月\d{1,2}日|"
    r"0[789]0[-−ー]?\d{4}[-−ー]?\d{4}|"
    r"(?:銀行|信金|信用金庫|支店|普通|当座)\s*[^\s、。]{1,12}|"
    r"(?:本名|氏名|免許証|パスポート|保険証|マイナンバー|社員番号|学籍番号|母の旧姓)[^\s、。？?]{0,4}\s*[^\s、。？?]{2,16})"
)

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
class PiiCheckResult:
    """ローカル PII ガードの判定結果。"""

    blocked: bool
    category: str
    reason_ja: str
    elapsed_ms: int
    skipped: bool = False


def _extract_last_user_text(messages: list[dict[str, Any]]) -> str:
    """直近のユーザー発話テキストを抽出する（ツール結果ターンは対象外）。"""
    if not messages:
        return ""
    last = messages[-1]
    if last.get("role") != "user":
        return ""
    content = last.get("content")
    if isinstance(content, str):
        return content.strip()[:MAX_GUARD_INPUT_CHARS]
    if isinstance(content, list):
        parts = [
            str(item.get("text") or "").strip()
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        return "\n".join(p for p in parts if p).strip()[:MAX_GUARD_INPUT_CHARS]
    return ""


async def check_pii_locally(messages: list[dict[str, Any]], cfg: dict[str, Any]) -> PiiCheckResult:
    """
    @title ローカル Qwen3Guard-Gen-4B による生個人情報チェック
    @description Qwen3Guard-Gen のネイティブ出力 (Safety / Categories) を解析し、
                 未マスクの PII が検知された場合のみ blocked=True を返す。
    @param messages Stage 1 でセキュアタグ化済みの OpenAI messages
    @param cfg router.json の local_pii_guard セクション
    @returns PiiCheckResult
    """
    if not cfg.get("enabled", True):
        return PiiCheckResult(blocked=False, category="disabled", reason_ja="", elapsed_ms=0, skipped=True)

    user_text = _extract_last_user_text(messages)
    if not user_text:
        return PiiCheckResult(blocked=False, category="empty", reason_ja="", elapsed_ms=0, skipped=True)

    # 既にセキュアタグ済みの箇所を検査時のみ無害な代名詞へ置き換えて誤検知を防ぐ（送信本体は変えない）
    inspect_text = _MASKED_TAG_RE.sub("そこ", user_text)

    base_url = str(cfg.get("base_url") or "http://127.0.0.1:8087/v1").rstrip("/")
    model = str(cfg.get("model") or "qwen3guard-4b")
    timeout_sec = float(cfg.get("timeout_sec") or 6.0)
    block_on_pii = bool(cfg.get("block_on_pii", True))
    fail_closed_unavail = bool(cfg.get("fail_closed_on_unavailable", False))

    # Qwen3Guard-Gen はシステムプロンプトを付けず user メッセージ単体で渡すのが公式仕様
    payload = {
        "model": model,
        "temperature": 0.0,
        "max_tokens": 48,
        "messages": [{"role": "user", "content": inspect_text}],
    }

    t0 = time.perf_counter()
    try:
        client = _get_client(timeout_sec)
        resp = await client.post(f"{base_url}/chat/completions", json=payload)
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}")
        data = resp.json()
        raw = str(data["choices"][0]["message"].get("content") or "").strip()
    except Exception as exc:
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        print(f"[local-pii-guard] unavailable ({type(exc).__name__}: {exc})", flush=True)
        if fail_closed_unavail:
            return PiiCheckResult(
                blocked=True,
                category="guard_unavailable",
                reason_ja="ローカル PII ガード（Qwen3Guard）に接続できなかったため、安全のため送信を中止しました。",
                elapsed_ms=elapsed_ms,
                skipped=False,
            )
        return PiiCheckResult(blocked=False, category="unavailable_skip", reason_ja="", elapsed_ms=elapsed_ms, skipped=True)

    m_safety = _SAFETY_RE.search(raw)
    m_cat = _CATEGORIES_RE.search(raw)
    safety = (m_safety.group(1).strip().lower() if m_safety else "safe")
    categories = (m_cat.group(1).strip() if m_cat else "None")

    is_pii = "pii" in categories.lower()
    strict_level = str(cfg.get("strict_level") or "balanced").strip().lower()
    if not block_on_pii or not is_pii:
        blocked = False
    elif safety == "unsafe":
        blocked = True
    elif safety == "controversial":
        # strict: 全てブロック / balanced: 具体的な実値（数字列・生年月日・銀行支店・本名等）がある時のみブロック
        blocked = True if strict_level == "strict" else bool(_CONCRETE_PII_SIGNAL_RE.search(inspect_text))
    else:
        blocked = False

    reason_ja = ""
    if blocked:
        reason_ja = (
            f"【送信を中止しました】ローカル PII ガード（`{model}`）が、セキュアタグ化されていない"
            f"個人情報（判定: `{safety}` / カテゴリ: `{categories}`）を検知したため、外部 AI への送信をブロックしました。\n\n"
            "この情報をセキュアタグとして保護するため、**セキュアコンテナ（ローカル専用入力画面）を出しますか？**\n"
            "（「出して」と返事するか、下のボタンを押してください）\n\n"
            "[🔒 住所をセキュア登録](#prompt:住所を書くためのセキュアコンテナを出して) "
            "[🔑 機密・個人情報をセキュア登録](#prompt:個人情報を登録するためのセキュアコンテナを出して)"
        )

    print(
        f"[local-pii-guard] {elapsed_ms}ms model={model} safety={safety} categories={categories} blocked={blocked}",
        flush=True,
    )
    return PiiCheckResult(
        blocked=blocked,
        category=categories if blocked else "safe",
        reason_ja=reason_ja,
        elapsed_ms=elapsed_ms,
        skipped=False,
    )
