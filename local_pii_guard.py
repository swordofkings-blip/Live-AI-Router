"""
@title Stage 2: ローカル Qwen3Guard-Gen PII 最終ガード (local_pii_guard.py)
@description Stage 1 でセキュアタグ化した後のユーザー発話をローカルの判定専用モデル
             Qwen3Guard-Gen (0.6B 既定 / 4B 対応, :8087) へネイティブ形式で渡し、
             0.6B が見逃しやすい日本の金融・公的番号ルール補完と組み合わせて
             未マスクの個人情報（PII）が残っていた場合はクラウド送信を中止する。
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import time
import unicodedata
from typing import Any

import httpx

# Qwen3Guard-Gen へ1チャンクあたり渡す文字数（長文は中抜きせず重複ありスライディングウィンドウで全区間検査する）
GUARD_CHUNK_CHARS = 2400
# チャンク境界をまたぐ PII（口座番号・電話番号等）の取りこぼしを防ぐオーバーラップ文字数
GUARD_CHUNK_OVERLAP = 240
# 異常に巨大な貼り付け時にレイテンシが爆発しないための最大チャンク数（最大約 13,200 字を Qwen3Guard で全量検査）
MAX_GUARD_CHUNKS = 6
# Hermes がユーザー発話末尾へ自動注入するシステム記憶ブロック（新規ユーザー入力ではなく誤検知源になるため検査から除外）
_MEMORY_CONTEXT_RE = re.compile(r"<memory-context\b[^>]*>[\s\S]*?</memory-context>", re.IGNORECASE)
_SAFETY_RE = re.compile(r"Safety:\s*([A-Za-z]+)", re.IGNORECASE)
_CATEGORIES_RE = re.compile(r"Categories:\s*([^\r\n]+)", re.IGNORECASE)
# controversial/PII 判定時に「具体的な実値が含まれているか」を見分ける手がかりパターン
# （「私の住所覚えてますか？」のような実値なし質問の誤ブロックを防ぐ）
_CONCRETE_PII_SIGNAL_RE = re.compile(
    r"(?:\d{4,}|\d{2,4}[-−ー―‐–]\d{2,4}|\d{4}年\d{1,2}月\d{1,2}日|"
    r"0[789]0[-−ー―‐–]?\d{4}[-−ー―‐–]?\d{4}|"
    r"(?:銀行|信金|信用金庫|支店|普通|当座)\s*[^\s、。]{1,12}|"
    r"(?:本名|氏名|免許証|パスポート|保険証|マイナンバー|社員番号|学籍番号|母の旧姓)[^\s、。？?]{0,4}\s*[^\s、。？?]{2,16})"
)
# 0.6B 等の軽量モデルが見逃しやすい日本の具体的金融・公的番号の補完ルール（実値数字がある場合のみ発火）
_JP_SEP = r"[\s\-−ー―‐–]"
_HIGH_CONF_JP_PII_RULES: list[tuple[str, re.Pattern[str]]] = [
    (
        "PII (銀行口座)",
        re.compile(
            rf"(?:銀行|信用金庫|信金|ゆうちょ|農協|労金|支店|口座番号)[\s\S]{{0,28}}?(?:普通|当座|貯蓄|口座番号|番号|No\.?|[:：は])?\s*(?:\d{ _JP_SEP }?){{5,8}}(?!\d)",
            re.IGNORECASE,
        ),
    ),
    (
        "PII (マイナンバー)",
        re.compile(rf"(?:マイナンバー|個人番号)[^\d]{{0,10}}(?:\d{ _JP_SEP }?){{12}}(?!\d)"),
    ),
    (
        "PII (公的ID)",
        re.compile(
            rf"(?:運転免許証|免許証番号|パスポート番号|旅券番号|基礎年金番号)[^\dA-Z]{{0,10}}[A-Z]{{0,2}}\d[\d\s\-−ー―‐–]{{6,14}}",
            re.IGNORECASE,
        ),
    ),
]


def _neutralize_known_tags(text: str, known_tags: list[str] | None) -> str:
    """既知の Stage 1 セキュアタグ名のみ中立化する（任意の <090...> によるバイパスを防止）。"""
    if not text or not known_tags:
        return text
    tags = sorted({t for t in known_tags if t}, key=len, reverse=True)
    if not tags:
        return text
    pat = re.compile("|".join(re.escape(t) for t in tags))
    return pat.sub("そこ", text)


def _match_high_conf_jp_pii(text: str) -> str:
    """NFKC 正規化（全角数字→半角）した上で、実値を伴う日本の金融・公的番号を検知する。"""
    norm = unicodedata.normalize("NFKC", text)
    for label, pat in _HIGH_CONF_JP_PII_RULES:
        if pat.search(norm):
            return label
    return ""


def _build_block_reason(model: str, safety: str, categories: str) -> str:
    return (
        f"【送信を中止しました】ローカル PII ガード（`{model}`）が、セキュアタグ化されていない"
        f"個人情報（判定: `{safety}` / カテゴリ: `{categories}`）を検知したため、外部 AI への送信をブロックしました。\n\n"
        "この情報をセキュアタグとして保護するため、**セキュアコンテナ（ローカル専用入力画面）を出しますか？**\n"
        "（「出して」と返事するか、下のボタンを押してください）\n\n"
        "[🔒 住所をセキュア登録](#prompt:住所を書くためのセキュアコンテナを出して) "
        "[🔑 機密・個人情報をセキュア登録](#prompt:個人情報を登録するためのセキュアコンテナを出して)"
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


def _extract_latest_inspect_text(messages: list[dict[str, Any]]) -> tuple[str, str]:
    """直近の user または tool メッセージ全文を抽出し、(role, full_text) を返す。"""
    if not messages:
        return "", ""
    last = messages[-1]
    role = str(last.get("role") or "")
    if role not in ("user", "tool"):
        return "", ""
    content = last.get("content")
    if isinstance(content, str):
        return role, content.strip()
    if isinstance(content, list):
        parts = [
            str(item.get("text") or "").strip()
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        return role, "\n".join(p for p in parts if p).strip()
    return role, ""


def _chunk_for_guard_model(text: str) -> list[str]:
    """
    @title 長文向け重複ありチャンク分割
    @description 中央を切り捨てず、先頭から末尾まで重複ウィンドウで分割して Qwen3Guard へ渡す。
                 上限チャンク数を超える極端な長文でも末尾チャンクを必ず含めて死角を最小化する。
    """
    cleaned = _MEMORY_CONTEXT_RE.sub("", text or "").strip()
    if not cleaned:
        return []
    if len(cleaned) <= GUARD_CHUNK_CHARS:
        return [cleaned]
    step = max(400, GUARD_CHUNK_CHARS - GUARD_CHUNK_OVERLAP)
    chunks: list[str] = []
    pos = 0
    while pos < len(cleaned) and len(chunks) < MAX_GUARD_CHUNKS:
        chunk = cleaned[pos : pos + GUARD_CHUNK_CHARS]
        chunks.append(chunk)
        if pos + GUARD_CHUNK_CHARS >= len(cleaned):
            break
        pos += step
    # 極端に長くて上限チャンクで打ち切られた場合、末尾チャンクも必ず検査対象に含める
    tail_chunk = cleaned[-GUARD_CHUNK_CHARS:]
    if chunks and tail_chunk != chunks[-1]:
        if len(chunks) >= MAX_GUARD_CHUNKS:
            chunks[-1] = tail_chunk
        else:
            chunks.append(tail_chunk)
    return chunks


async def check_pii_locally(
    messages: list[dict[str, Any]],
    cfg: dict[str, Any],
    known_tags: list[str] | None = None,
) -> PiiCheckResult:
    """
    @title ローカル Qwen3Guard-Gen による生個人情報チェック
    @description 既知タグ名のみ中立化した上で、全文に対する高精度日本語ルール＋
                 Qwen3Guard-Gen ネイティブ判定を行い、未マスク PII 検知時に blocked=True を返す。
    @param messages Stage 1 でセキュアタグ化済みの OpenAI messages
    @param cfg router.json の local_pii_guard セクション
    @param known_tags Stage 1 で登録・定義済みの既知タグ名一覧
    @returns PiiCheckResult
    """
    if not cfg.get("enabled", True):
        return PiiCheckResult(blocked=False, category="disabled", reason_ja="", elapsed_ms=0, skipped=True)

    role, full_text = _extract_latest_inspect_text(messages)
    if not full_text:
        return PiiCheckResult(blocked=False, category="empty", reason_ja="", elapsed_ms=0, skipped=True)

    # C-3 対策: 既知の Stage 1 セキュアタグ名のみ中立化する（任意の <...> は消さない）
    neutralized_full = _neutralize_known_tags(full_text, known_tags)

    base_url = str(cfg.get("base_url") or "http://127.0.0.1:8087/v1").rstrip("/")
    model = str(cfg.get("model") or "qwen3guard-0.6b")
    timeout_sec = float(cfg.get("timeout_sec") or 6.0)
    block_on_pii = bool(cfg.get("block_on_pii", True))
    fail_closed_unavail = bool(cfg.get("fail_closed_on_unavailable", False))

    # H-1 対策: 長さ上限なしで全文（user・tool 双方、<memory-context> 除く）に対し高精度金融・公的番号ルールを実行
    rule_target = _MEMORY_CONTEXT_RE.sub("", neutralized_full)
    if block_on_pii:
        jp_hit = _match_high_conf_jp_pii(rule_target)
        if jp_hit:
            print(f"[local-pii-guard] 0ms role={role} model={model} rule_hit={jp_hit} blocked=True", flush=True)
            return PiiCheckResult(
                blocked=True,
                category=jp_hit,
                reason_ja=_build_block_reason(model, "rule", jp_hit),
                elapsed_ms=0,
                skipped=False,
            )

    # tool ターンは JSON 出力等の誤爆を避け、上記ルール検査のみで通過させる（user ターンは Qwen3Guard へ渡す）
    if role != "user":
        return PiiCheckResult(blocked=False, category="tool_safe", reason_ja="", elapsed_ms=0, skipped=False)

    chunks = _chunk_for_guard_model(neutralized_full)
    if not chunks:
        return PiiCheckResult(blocked=False, category="empty", reason_ja="", elapsed_ms=0, skipped=True)

    strict_level = str(cfg.get("strict_level") or "balanced").strip().lower()
    t0 = time.perf_counter()
    final_safety = "safe"
    final_categories = "None"
    blocked = False
    try:
        client = _get_client(timeout_sec)
        for chunk_text in chunks:
            # Qwen3Guard-Gen はシステムプロンプトを付けず user メッセージ単体で渡すのが公式仕様
            payload = {
                "model": model,
                "temperature": 0.0,
                "max_tokens": 48,
                "messages": [{"role": "user", "content": chunk_text}],
            }
            resp = await client.post(f"{base_url}/chat/completions", json=payload, timeout=timeout_sec)
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code}")
            data = resp.json()
            raw = str(data["choices"][0]["message"].get("content") or "").strip()

            m_safety = _SAFETY_RE.search(raw)
            m_cat = _CATEGORIES_RE.search(raw)
            safety = (m_safety.group(1).strip().lower() if m_safety else "safe")
            categories = (m_cat.group(1).strip() if m_cat else "None")
            is_pii = "pii" in categories.lower()

            chunk_blocked = False
            if block_on_pii and is_pii:
                if safety == "unsafe":
                    chunk_blocked = True
                elif safety == "controversial":
                    chunk_blocked = True if strict_level == "strict" else bool(_CONCRETE_PII_SIGNAL_RE.search(chunk_text))

            if chunk_blocked:
                final_safety = safety
                final_categories = categories
                blocked = True
                break
            if safety != "safe" and final_safety == "safe":
                final_safety = safety
                final_categories = categories
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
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

    reason_ja = _build_block_reason(model, final_safety, final_categories) if blocked else ""

    print(
        f"[local-pii-guard] {elapsed_ms}ms chunks={len(chunks)} model={model} safety={final_safety} categories={final_categories} blocked={blocked}",
        flush=True,
    )
    return PiiCheckResult(
        blocked=blocked,
        category=final_categories if blocked else "safe",
        reason_ja=reason_ja,
        elapsed_ms=elapsed_ms,
        skipped=False,
    )
