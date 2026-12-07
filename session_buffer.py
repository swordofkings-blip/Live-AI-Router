"""
@title Stage 2.5: 論理セッション維持バッファ (session_buffer.py)
@description Gemini Live の約8分ごとの物理セッション立て直しや Hermes 側のリセットをまたいで、
             「論理的に1つの会話」として継続させるためのセッション内維持ストア＆復元パケット生成器。
             Stage 1 タグ化済みテキストのみを専用 SQLite (session_buffer.db) へ保持し、
             長期 RAG (rag_memory.db) とは完全分離・競合回避・fail-open で動作する。
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Iterator
import urllib.request

from tool_state_guard import analyze_task_tool_state

# Gemini Embedding API ベース URL（API キーは必ず x-goog-api-key ヘッダで送信する）
EMBED_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
# 既定の Embedding モデル（第一候補: Embedding 2、障害・429時フォールバック: Embedding 1）
DEFAULT_PRIMARY_EMBED_MODEL = "models/gemini-embedding-2"
DEFAULT_FALLBACK_EMBED_MODEL = "models/gemini-embedding-001"
# チャットの体感速度を落とさないための短めタイムアウト（秒）
DEFAULT_EMBED_TIMEOUT_SEC = 4.0
# 復元パケット全体の既定文字数予算（要件目安 2,400〜4,000 字）
DEFAULT_MAX_RESTORE_CHARS = 3600
# Hermes-RAG の [Recalled Long-Term Memory] が大きく注入済みの場合の調整予算上限
RAG_COEXIST_RESTORE_CHARS = 2600
# 直近原文として保持する既定メッセージ数（user/assistant 合計 6 件＝3往復）
DEFAULT_RECENT_TURNS = 6
# 1メッセージ単体が突出して長い場合のソフト上限（長文・@url 添付の要点を崩さず他ターンも守る 900 字）
SINGLE_MSG_SOFT_CAP = 900
# --- Attached Context --- (@url / @file 添付) を破棄せず保持する上限文字数
ATTACHED_CONTEXT_CAP = 1200
# 論理セッションの有効期限（時間）と、期限切れ後の軽量引き継ぎカード保持日数
DEFAULT_EXPIRE_HOURS = 24.0
DEFAULT_ARCHIVE_RETENTION_DAYS = 7.0
# 明示セッションIDが取れない場合に同一論理セッションとみなす無活動時間（分）
DEFAULT_FALLBACK_IDLE_MINUTES = 30.0
# 意味検索の上位件数および最低コサイン類似度しきい値
DEFAULT_SEMANTIC_TOP_K = 5
DEFAULT_MIN_SIMILARITY = 0.35
# 非 pinned の極短相槌（「はい」「OK」等）に対する Embedding 節約しきい値（文字数）
MIN_EMBED_CHARS = 10
# 24時間超経過時の軽量引き継ぎカードの最大文字数
ARCHIVED_SUMMARY_MAX_CHARS = 400
# 1論理セッション内に保持する最大ターン数（長期化による SQLite 肥大化防止）
MAX_STORED_TURNS_PER_SESSION = 300

# Hermes が memory provider (Hermes-RAG 等) の出力を包む <memory-context>...</memory-context> ブロック
_MEMORY_CONTEXT_RE = re.compile(
    r"<memory-context\b[^>]*>[\s\S]*?</memory-context>",
    re.IGNORECASE,
)
# Hermes-RAG-for-Gemini の注入ブロック（保存・pinned判定・Embedding対象から除外する）
_RAG_BLOCK_RE = re.compile(
    r"\[Recalled Long-Term Memory[^\]]*\][\s\S]*?(?=\n{2,}(?!- \(#)|\Z)",
    re.IGNORECASE,
)
# ルーター自身が注入した Session Buffer パケット（再帰保存・二重取り込みを防止）
_SELF_RESTORE_BLOCK_RE = re.compile(
    r"\[Session Buffer[^\]]*\][\s\S]*?\[/Session Buffer\]\s*",
    re.IGNORECASE,
)
# 過去ターンのルーター付与音声引用行・保護バッジ
_TRAILING_META_QUOTE_RE = re.compile(r"(?:\n+\s*>\s*(?:🔊|🛡️|⚠️)[^\n]*)+$", re.MULTILINE)

# ユーザーの訂正・否定を検出するルール（最優先 pinned 対象）
_CORRECTION_RE = re.compile(
    r"(?:違う|ちがう|じゃな[いく]|ではな[いく]|ではなくて|じゃなくて|"
    r"訂正|間違い|誤り|やり直し|やめて|中止して|使わない|使うな|不要です|不要に|"
    r"そうじゃな|そうではな|ではなく|じゃなく|"
    r"\binstead of\b|\bnot\s+.{1,40}\s+but\b|\bcorrection\b)",
    re.IGNORECASE,
)
# 方針決定・制約固定を検出するルール（pinned 対象）
_DECISION_RE = re.compile(
    r"(?:に統一|で統一|に決定|で決定|で進めて|にしてください|にして[。！!、\s]?$|"
    r"を優先|は必須|を必須|必ず.{1,24}(?:して|に|を)|絶対に.{1,24}(?:しない|禁止|して)|"
    r"前提として|ルールとして)",
    re.IGNORECASE,
)
# 24時間超えアーカイブからの再開意図を示す表現（別スレッド時のみ参照）
_CONTINUATION_HINT_RE = re.compile(
    r"(?:昨日の続き|前回の続き|さっきの続き|前の続き|続きから|続きをお願い|昨日の件|前回の件)",
    re.IGNORECASE,
)


@dataclass
class SessionBufferResult:
    """Stage 2.5 前処理の結果（server.py / live_backend.py 連携用）。"""

    session_id: str = ""
    profile: str = "default"
    physical_reset: bool = False
    reset_reason: str = ""
    restore_packet: str = ""
    semantic_hits: int = 0
    injected_chars: int = 0
    used_archived_resume: bool = False
    rag_chars_present: int = 0
    query_text: str = ""


@dataclass
class WorkState:
    """構造化された作業状態スナップショット。"""

    current_task: str = ""
    completed: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "current_task": self.current_task,
            "completed": self.completed[-8:],
            "failed": self.failed[-5:],
            "pending": self.pending[-5:],
        }

    @classmethod
    def from_json(cls, raw: str) -> "WorkState":
        if not raw:
            return cls()
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return cls(
                    current_task=str(obj.get("current_task") or ""),
                    completed=[str(x) for x in (obj.get("completed") or []) if x],
                    failed=[str(x) for x in (obj.get("failed") or []) if x],
                    pending=[str(x) for x in (obj.get("pending") or []) if x],
                )
        except Exception:
            pass
        return cls()


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(it.get("text", ""))
            for it in content
            if isinstance(it, dict) and it.get("type") == "text"
        )
    return ""


def _strip_injected_noise(text: str) -> tuple[str, int, str]:
    """
    @title Hermes-RAG 注入ブロック・自己パケット・末尾バッジの分離
    @description Stage 2.5 の保存・pinned判定・Embedding対象から他プラグインの注入テキストを除外する。
    @param text タグ化済みメッセージ文字列
    @returns (クリーン本文, 検出されたRAGブロック文字数, 検出されたRAG本文)
    """
    if not text:
        return "", 0, ""
    rag_texts: list[str] = []

    def _collect_rag(m: re.Match[str]) -> str:
        rag_texts.append(m.group(0))
        return "\n"

    work = _SELF_RESTORE_BLOCK_RE.sub("", text)
    work = _MEMORY_CONTEXT_RE.sub(_collect_rag, work)
    work = _RAG_BLOCK_RE.sub(_collect_rag, work)
    work = _TRAILING_META_QUOTE_RE.sub("", work.rstrip())
    # @url / @file 添付 (--- Attached Context ---) は全捨てせず先頭末尾を保持し、上限超過時は省略文字数を明示する
    attach_idx = work.find("\n--- Attached Context ---")
    if attach_idx != -1:
        head_u = work[:attach_idx].strip()
        tail_ctx = work[attach_idx:].strip()
        if len(tail_ctx) > ATTACHED_CONTEXT_CAP:
            orig_len = len(tail_ctx)
            h = int(ATTACHED_CONTEXT_CAP * 0.7)
            t = max(120, ATTACHED_CONTEXT_CAP - h - 40)
            omitted = max(0, orig_len - h - t)
            tail_ctx = (
                f"{tail_ctx[:h]}\n"
                f"【⚠️ 添付長文省略: 添付コンテキスト全{orig_len}字のうち中央{omitted}字を省略。"
                "省略箇所は推測せず『添付が長すぎて途中が読めなかった』と正直に伝えること】\n"
                f"{tail_ctx[-t:]}"
            )
        work = f"{head_u}\n{tail_ctx}".strip() if head_u else tail_ctx
    clean = re.sub(r"\n{3,}", "\n\n", work).strip()
    rag_joined = "\n".join(rag_texts)
    return clean, len(rag_joined), rag_joined


def _detect_pin(role: str, clean_text: str) -> tuple[bool, str]:
    """ユーザー発話本体（添付外部記事を除く）に含まれる訂正・否定・方針決定を検出し pinned フラグを返す。"""
    if role != "user" or not clean_text or len(clean_text) < 3:
        return False, ""
    # 外部記事（--- Attached Context ---）内の否定表現で誤ピン留めしないよう、ユーザー入力本体のみ判定する
    attach_idx = clean_text.find("--- Attached Context ---")
    user_only = clean_text[:attach_idx].strip() if attach_idx != -1 else clean_text
    if len(user_only) < 3:
        return False, ""
    if _CORRECTION_RE.search(user_only):
        return True, "correction"
    if _DECISION_RE.search(user_only):
        return True, "decision"
    return False, ""


def _normalize_model_path(model_name: str) -> str:
    m = (model_name or "").strip()
    if not m:
        return ""
    return m if m.startswith("models/") else f"models/{m}"


def _cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    na = math.sqrt(sum(a * a for a in vec_a))
    nb = math.sqrt(sum(b * b for b in vec_b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _soft_clip_message(text: str, cap: int = SINGLE_MSG_SOFT_CAP) -> str:
    if len(text) <= cap:
        return text
    orig_len = len(text)
    head = int(cap * 0.65)
    tail = max(80, cap - head - 48)
    omitted = max(0, orig_len - head - tail)
    return f"{text[:head]}…【⚠️ 長文省略: 全{orig_len}字中・中央{omitted}字省略/推測禁止】…{text[-tail:]}"


def _short_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:12]


def _normalize_for_dedup(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").lower())


def _is_overlapping_with_rag(candidate: str, rag_norm: str) -> bool:
    """意味検索ヒットが既に [Recalled Long-Term Memory] へ入っている文と重複していないか判定する。"""
    if not rag_norm or not candidate:
        return False
    cand_norm = _normalize_for_dedup(candidate)
    if len(cand_norm) < 12:
        return False
    probe = cand_norm[:40]
    return probe in rag_norm


def _extract_dialogue_messages(tagged_messages: list[dict[str, Any]]) -> tuple[list[tuple[str, str]], int, str]:
    """
    OpenAI メッセージ配列から system / tool を除いた (role, clean_text) 対話列と、
    リクエスト内に含まれる Hermes-RAG 注入ブロック情報を抽出する。
    """
    dialogue: list[tuple[str, str]] = []
    total_rag_chars = 0
    rag_parts: list[str] = []

    for msg in tagged_messages:
        role = str(msg.get("role") or "")
        raw = _extract_text(msg.get("content"))
        clean, r_len, r_txt = _strip_injected_noise(raw)
        if r_len:
            total_rag_chars += r_len
            rag_parts.append(r_txt)
        if role in ("user", "assistant") and clean:
            dialogue.append((role, clean))

    return dialogue, total_rag_chars, "\n".join(rag_parts)


def _compute_prefix_hash(dialogue: list[tuple[str, str]], count: int = 2) -> str:
    """会話冒頭（最大 count 発話）のハッシュ。物理リセット・圧縮検出に使用する。"""
    if not dialogue:
        return ""
    head = dialogue[:count]
    raw = json.dumps(head, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _build_archived_summary(pinned_rows: list[str], work_state: WorkState) -> str:
    """24時間期限切れ時に最大7日間だけ残す超軽量引き継ぎカード（最大400字）を生成する。"""
    lines: list[str] = []
    if work_state.current_task:
        lines.append(f"前回作業: {work_state.current_task[:110]}")
    if pinned_rows:
        for p in pinned_rows[-3:]:
            lines.append(f"決定/訂正: {p[:90]}")
    if work_state.pending:
        lines.append("未完了: " + "; ".join(work_state.pending[-2:])[:110])
    elif work_state.failed:
        lines.append("未解消エラー: " + "; ".join(work_state.failed[-2:])[:110])
    out = "\n".join(lines).strip()
    if len(out) > ARCHIVED_SUMMARY_MAX_CHARS:
        return out[: ARCHIVED_SUMMARY_MAX_CHARS - 1] + "…"
    return out


class SessionBuffer:
    """
    @title Stage 2.5 論理セッション維持バッファ
    @description SQLite (session_buffer.db) と非対称 Gemini Embedding を用い、
                 物理セッション立て直し時の復元パケット生成と fail-open 継続を提供する。
    """

    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(db_path)
        self._lock = threading.Lock()
        # 保存時 Embedding を非同期実行して応答レイテンシを増やさないための単一ワーカー
        self._embed_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="session-buf-embed")
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=10.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS logical_sessions (
                    session_id TEXT PRIMARY KEY,
                    profile TEXT NOT NULL DEFAULT 'default',
                    created_at REAL NOT NULL,
                    last_active_at REAL NOT NULL,
                    last_msg_count INTEGER NOT NULL DEFAULT 0,
                    last_prefix_hash TEXT NOT NULL DEFAULT '',
                    physical_epoch INTEGER NOT NULL DEFAULT 1,
                    work_state_json TEXT NOT NULL DEFAULT '{}',
                    archived_summary TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active'
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS session_turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    turn_index INTEGER NOT NULL DEFAULT 0,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    embed_model TEXT NOT NULL DEFAULT '',
                    embedding_json TEXT NOT NULL DEFAULT '[]',
                    pinned INTEGER NOT NULL DEFAULT 0,
                    pin_reason TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_session_turns_sid_id ON session_turns(session_id, id)"
            )
            conn.commit()

    def close(self) -> None:
        self._embed_executor.shutdown(wait=False)

    # ------------------------------------------------------------------
    # Embedding API (非対称方式: RETRIEVAL_DOCUMENT / RETRIEVAL_QUERY)
    # ------------------------------------------------------------------
    def _call_embed_api(
        self,
        api_key: str,
        model: str,
        text: str,
        task_type: str,
        timeout_sec: float,
    ) -> list[float]:
        model_path = _normalize_model_path(model)
        if not model_path:
            raise RuntimeError("empty embed model")
        url = f"{EMBED_API_BASE}/{model_path}:embedContent"
        payload = {
            "model": model_path,
            "content": {"parts": [{"text": text}]},
            "taskType": task_type,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "x-goog-api-key": api_key,
                "Content-Type": "application/json; charset=utf-8",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        values = (data.get("embedding") or {}).get("values")
        if not isinstance(values, list) or not values:
            raise RuntimeError(f"empty embedding from {model_path}")
        return [float(x) for x in values]

    def _embed_with_fallback(
        self,
        api_key: str,
        text: str,
        task_type: str,
        cfg: dict[str, Any],
    ) -> tuple[str, list[float]]:
        """第一候補 -> フォールバック -> fail-open ("", []) の順で Embedding を取得する。"""
        if not cfg.get("embedding_enabled", True) or not api_key or not text.strip():
            return "", []
        primary = _normalize_model_path(str(cfg.get("primary_embed_model") or DEFAULT_PRIMARY_EMBED_MODEL))
        fallback = _normalize_model_path(str(cfg.get("fallback_embed_model") or DEFAULT_FALLBACK_EMBED_MODEL))
        timeout_sec = float(cfg.get("embed_timeout_sec") or DEFAULT_EMBED_TIMEOUT_SEC)
        candidates = [m for m in (primary, fallback) if m]
        # 重複排除しつつ順序維持
        ordered: list[str] = []
        for m in candidates:
            if m not in ordered:
                ordered.append(m)

        for model in ordered:
            try:
                vec = self._call_embed_api(api_key, model, text[:2000], task_type, timeout_sec)
                return model, vec
            except Exception as exc:
                print(
                    f"[session-buffer] embed fail-open ({model}, {type(exc).__name__})",
                    flush=True,
                )
        return "", []

    def _schedule_turn_embedding(
        self,
        turn_row_id: int,
        text: str,
        api_key: str,
        cfg: dict[str, Any],
        pinned: bool,
    ) -> None:
        """ドキュメント Embedding をバックグラウンド実行して DB 行へ後付け保存する。"""
        if not cfg.get("embedding_enabled", True) or not api_key:
            return
        if not pinned and len(text.strip()) < MIN_EMBED_CHARS:
            return

        def _worker() -> None:
            model_used, vec = self._embed_with_fallback(api_key, text, "RETRIEVAL_DOCUMENT", cfg)
            if not vec:
                return
            try:
                with self._lock, self._connect() as conn:
                    conn.execute(
                        "UPDATE session_turns SET embed_model = ?, embedding_json = ? WHERE id = ?",
                        (model_used, json.dumps(vec), turn_row_id),
                    )
                    conn.commit()
            except Exception:
                pass

        self._embed_executor.submit(_worker)

    # ------------------------------------------------------------------
    # 期限切れ管理（24h アクティブ -> 7日軽量アーカイブ -> 完全パージ）
    # ------------------------------------------------------------------
    def _expire_stale_sessions(self, conn: sqlite3.Connection, now: float, cfg: dict[str, Any]) -> None:
        expire_sec = float(cfg.get("expire_hours") or DEFAULT_EXPIRE_HOURS) * 3600.0
        retention_sec = float(cfg.get("archive_retention_days") or DEFAULT_ARCHIVE_RETENTION_DAYS) * 86400.0

        # 1. 24時間超過した active セッションを expired 化し、生ターンを削除して軽量引き継ぎカードのみ残す
        stale_rows = conn.execute(
            "SELECT session_id, work_state_json FROM logical_sessions WHERE status = 'active' AND (? - last_active_at) > ?",
            (now, expire_sec),
        ).fetchall()
        for sid, ws_json in stale_rows:
            pinned_rows = [
                r[0]
                for r in conn.execute(
                    "SELECT content FROM session_turns WHERE session_id = ? AND pinned = 1 ORDER BY id ASC",
                    (sid,),
                ).fetchall()
            ]
            ws = WorkState.from_json(ws_json or "")
            summary = _build_archived_summary(pinned_rows, ws)
            conn.execute("DELETE FROM session_turns WHERE session_id = ?", (sid,))
            conn.execute(
                "UPDATE logical_sessions SET status = 'expired', archived_summary = ?, last_msg_count = 0, last_prefix_hash = '' WHERE session_id = ?",
                (summary, sid),
            )

        # 2. 7日超過した expired セッションを完全削除
        conn.execute(
            "DELETE FROM logical_sessions WHERE status = 'expired' AND (? - last_active_at) > ?",
            (now, retention_sec),
        )

    # ------------------------------------------------------------------
    # 論理セッション解決・保存・作業状態更新
    # ------------------------------------------------------------------
    def _extract_explicit_ids(
        self,
        headers: dict[str, str] | None,
        body: dict[str, Any] | None,
    ) -> tuple[str, str]:
        """リクエストヘッダ・ボディから (profile, explicit_session_id) を取得する。"""
        low_headers = {str(k).lower(): str(v).strip() for k, v in (headers or {}).items() if v is not None}
        profile = low_headers.get("x-hermes-profile") or low_headers.get("x-profile") or "default"
        profile = re.sub(r"[^a-zA-Z0-9_.-]", "_", profile)[:48] or "default"

        explicit_sid = (
            low_headers.get("x-hermes-session-id")
            or low_headers.get("x-session-id")
            or low_headers.get("x-conversation-id")
            or ""
        )
        if not explicit_sid and isinstance(body, dict):
            meta = body.get("metadata")
            if isinstance(meta, dict):
                explicit_sid = str(
                    meta.get("session_id")
                    or meta.get("live_session_id")
                    or meta.get("conversation_id")
                    or ""
                ).strip()
            if not explicit_sid and isinstance(body.get("prompt_cache_key"), str):
                explicit_sid = body["prompt_cache_key"].strip()
            if not explicit_sid and isinstance(body.get("user"), str):
                u_val = body["user"].strip()
                if u_val and u_val.lower() not in ("default", "user", "hermes"):
                    explicit_sid = u_val
        if explicit_sid:
            explicit_sid = re.sub(r"[^a-zA-Z0-9_:.-]", "_", explicit_sid)[:96]
        return profile, explicit_sid

    def _insert_turn_if_new(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        role: str,
        content: str,
        now: float,
        api_key: str,
        cfg: dict[str, Any],
        *,
        sync_embed: bool = False,
    ) -> int | None:
        """直前同一内容の重複を避けてターンを保存し、行IDを返す。"""
        clean = (content or "").strip()
        if not clean:
            return None
        c_hash = _short_hash(f"{role}:{clean}")
        # 直近4件以内の同一 role+content 重複保存を防止（ツール往復中の再送でも重複しない）
        recent_hashes = {
            r[0]
            for r in conn.execute(
                "SELECT content_hash FROM session_turns WHERE session_id = ? ORDER BY id DESC LIMIT 4",
                (session_id,),
            ).fetchall()
        }
        if c_hash in recent_hashes:
            return None

        pinned, pin_reason = _detect_pin(role, clean)
        next_idx_row = conn.execute(
            "SELECT COALESCE(MAX(turn_index), 0) + 1 FROM session_turns WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        turn_index = int(next_idx_row[0]) if next_idx_row else 1

        embed_model = ""
        embed_json = "[]"
        if sync_embed and cfg.get("embedding_enabled", True) and api_key and (pinned or len(clean) >= MIN_EMBED_CHARS):
            embed_model, vec = self._embed_with_fallback(api_key, clean, "RETRIEVAL_DOCUMENT", cfg)
            if vec:
                embed_json = json.dumps(vec)

        cur = conn.execute(
            """
            INSERT INTO session_turns
                (session_id, turn_index, role, content, content_hash, embed_model, embedding_json, pinned, pin_reason, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (session_id, turn_index, role, clean, c_hash, embed_model, embed_json, 1 if pinned else 0, pin_reason, now),
        )
        row_id = int(cur.lastrowid)

        # 上限超過時は非 pinned の最古ターンから整理
        cnt = conn.execute("SELECT COUNT(*) FROM session_turns WHERE session_id = ?", (session_id,)).fetchone()[0]
        if cnt > MAX_STORED_TURNS_PER_SESSION:
            excess = cnt - MAX_STORED_TURNS_PER_SESSION
            conn.execute(
                """
                DELETE FROM session_turns WHERE id IN (
                    SELECT id FROM session_turns
                    WHERE session_id = ? AND pinned = 0
                    ORDER BY id ASC LIMIT ?
                )
                """,
                (session_id, excess),
            )

        if not sync_embed:
            self._schedule_turn_embedding(row_id, clean, api_key, cfg, pinned=pinned)
        return row_id

    def _update_work_state(
        self,
        prev_state: WorkState,
        tagged_messages: list[dict[str, Any]],
        latest_user_text: str,
    ) -> WorkState:
        """既存 tool_state_guard の解析結果を取り込み、作業状態スナップショットを更新する。"""
        ws = WorkState(
            current_task=prev_state.current_task,
            completed=list(prev_state.completed),
            failed=list(prev_state.failed),
            pending=list(prev_state.pending),
        )
        # 短い相槌だけで current_task を上書きしない（10文字以上または新規タスク開始時）
        if latest_user_text and (len(latest_user_text) >= 10 or not ws.current_task):
            if not re.match(r"^(?:はい|うん|ok|了解|わかった|ありがとう|続き|さっき)[。！!？?]*$", latest_user_text.strip(), re.IGNORECASE):
                ws.current_task = latest_user_text[:160]

        tstate = analyze_task_tool_state(tagged_messages)
        if tstate.tool_calls_count > 0:
            # 成功した変更・主要ツールを completed へ記録し、解消済みの失敗を failed から除外
            for rec in tstate.records:
                label = f"{rec.name}({rec.target_path})" if rec.target_path else rec.name
                if not rec.failed and rec.name in ("write_file", "patch", "skill_manage", "cronjob_manage", "memory", "terminal", "execute_code"):
                    if label not in ws.completed:
                        ws.completed.append(label)
                    # 同ツールの過去失敗を解消扱いで除去
                    ws.failed = [f for f in ws.failed if not f.startswith(f"{rec.name}:") and not f.startswith(f"{label}:")]
            # 現在の未解消エラーを failed へ反映
            for urec in tstate.unresolved_failures:
                flabel = f"{urec.name}({urec.target_path}): {urec.error_summary[:80]}" if urec.target_path else f"{urec.name}: {urec.error_summary[:80]}"
                if flabel not in ws.failed:
                    ws.failed.append(flabel)
            # 未検証コードや未解消エラーを pending へ反映
            new_pending: list[str] = []
            for path in tstate.unverified_code_writes:
                new_pending.append(f"動作確認未実施: {path}")
            for urec in tstate.unresolved_failures:
                new_pending.append(f"エラー対応待ち: {urec.name}")
            ws.pending = new_pending[:5]

        return ws

    # ------------------------------------------------------------------
    # 復元パケット生成（予算管理: a. pinned -> b. work_state -> c. recent -> d. semantic top5）
    # ------------------------------------------------------------------
    def build_restore_packet(
        self,
        session_id: str,
        query_text: str,
        api_key: str,
        cfg: dict[str, Any],
        *,
        rag_chars_present: int = 0,
        rag_text_present: str = "",
        archived_resume_note: str = "",
        exclude_latest_if_matches_query: bool = False,
    ) -> tuple[str, int]:
        """
        @title 物理セッション立て直し用の復元パケット生成
        @description 予算内（目安 2,400〜4,000 字）で a. pinned -> b. 作業状態 -> c. 直近ターン -> d. 意味検索 top5
                     を優先順で組み立てる。Embedding 障害時は fail-open で a + b + c のみ返す。
        @returns (復元パケット文字列, 意味検索ヒット件数)
        """
        max_total = int(cfg.get("max_restore_chars") or DEFAULT_MAX_RESTORE_CHARS)
        # Hermes-RAG が大きく入っている場合は Live WS 圧迫を防ぐため総予算を自動調整
        if rag_chars_present >= 1000:
            max_total = min(max_total, RAG_COEXIST_RESTORE_CHARS)
        recent_n = max(2, int(cfg.get("recent_turns") or DEFAULT_RECENT_TURNS))
        top_k = max(1, int(cfg.get("semantic_top_k") or DEFAULT_SEMANTIC_TOP_K))
        min_sim = float(cfg.get("min_similarity") or DEFAULT_MIN_SIMILARITY)

        with self._lock, self._connect() as conn:
            sess_row = conn.execute(
                "SELECT work_state_json, physical_epoch FROM logical_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            turn_rows = conn.execute(
                """
                SELECT id, role, content, embed_model, embedding_json, pinned, pin_reason
                FROM session_turns
                WHERE session_id = ?
                ORDER BY id ASC
                """,
                (session_id,),
            ).fetchall()

        if not sess_row and not archived_resume_note:
            return "", 0

        if exclude_latest_if_matches_query and turn_rows and query_text.strip():
            if turn_rows[-1][1] == "user" and turn_rows[-1][2].strip() == query_text.strip():
                turn_rows = turn_rows[:-1]
            # 初回ターン（過去履歴なし）での不要な復元パケット注入を防止
            if not turn_rows and not archived_resume_note:
                return "", 0

        ws = WorkState.from_json(sess_row[0] if sess_row else "")

        # 24時間超えの軽量引き継ぎカードのみの場合
        if not turn_rows and archived_resume_note:
            pkt = (
                "[Session Buffer — 24時間超経過・前回引き継ぎ参考メモ]\n"
                "※前回セッションから24時間以上経過しています。無関係な新規話題なら無視してください。\n"
                f"{archived_resume_note}\n"
                "[/Session Buffer]"
            )
            return pkt[:max_total], 0

        header = (
            "[Session Buffer — 現在の論理セッション復元 (最優先)]\n"
            "ここは物理セッション立て直し前の継続文脈です。"
            "[Recalled Long-Term Memory] 等の過去記憶と矛盾する場合は、"
            "必ずこちらの pinned（訂正・決定）と最新作業状態を最優先してください。"
        )
        footer = "[/Session Buffer]"
        used_chars = len(header) + len(footer) + 4
        sections: list[str] = [header]

        # 予算配分（比率ベースで max_total に収める）
        pinned_budget = min(800, int(max_total * 0.28))
        state_budget = min(600, int(max_total * 0.20))
        recent_budget = min(1400, int(max_total * 0.42))

        included_ids: set[int] = set()

        # --- a. pinned（最優先：最新訂正を優先して収める） ---
        pinned_rows = [r for r in turn_rows if r[5] == 1]
        if pinned_rows:
            pin_lines: list[str] = ["### 確定・訂正事項 (pinned / 最優先)"]
            pin_chars = len(pin_lines[0])
            selected_pins: list[tuple[int, str]] = []
            # 新しい訂正を優先して選定し、表示時は時系列順へ戻す
            for r in reversed(pinned_rows):
                line = f"- [{r[6] or 'pinned'}] {_soft_clip_message(r[2], 240)}"
                if pin_chars + len(line) + 1 > pinned_budget and selected_pins:
                    break
                selected_pins.append((r[0], line))
                pin_chars += len(line) + 1
            for rid, line in reversed(selected_pins):
                pin_lines.append(line)
                included_ids.add(rid)
            sec = "\n".join(pin_lines)
            sections.append(sec)
            used_chars += len(sec) + 2

        # --- b. 作業状態スナップショット ---
        state_lines: list[str] = ["### 作業状態スナップショット"]
        has_state = False
        if ws.current_task:
            state_lines.append(f"- current_task: {ws.current_task}")
            has_state = True
        if ws.completed:
            state_lines.append("- completed: " + ", ".join(ws.completed[-5:]))
            has_state = True
        if ws.failed:
            state_lines.append("- failed: " + "; ".join(ws.failed[-3:]))
            has_state = True
        if ws.pending:
            state_lines.append("- pending: " + "; ".join(ws.pending[-3:]))
            has_state = True
        if has_state:
            sec = "\n".join(state_lines)
            if len(sec) > state_budget:
                sec = sec[: state_budget - 1] + "…"
            sections.append(sec)
            used_chars += len(sec) + 2

        # --- c. 直近 N メッセージ（原文のまま・長文単体のみソフトキャップ） ---
        # 今送られてきた最新の現在ユーザー発話そのものは末尾に重複させないよう直前ターン群を対象
        candidate_recent = turn_rows[-recent_n:]
        if candidate_recent:
            rec_lines: list[str] = [f"### 直近の会話（最大{recent_n}件）"]
            rec_chars = len(rec_lines[0])
            picked_recent: list[tuple[int, str]] = []
            avail_recent = min(recent_budget, max(260, max_total - used_chars))
            for r in reversed(candidate_recent):
                role_lbl = "User" if r[1] == "user" else "Assistant"
                line = f"- {role_lbl}: {_soft_clip_message(r[2], SINGLE_MSG_SOFT_CAP)}"
                # 最低2件（直近1往復）は優先保証、それ以降は予算内に収める
                if len(picked_recent) >= 2 and (rec_chars + len(line) + 1 > avail_recent):
                    break
                picked_recent.append((r[0], line))
                rec_chars += len(line) + 1
            for rid, line in reversed(picked_recent):
                rec_lines.append(line)
                included_ids.add(rid)
            sec = "\n".join(rec_lines)
            sections.append(sec)
            used_chars += len(sec) + 2

        # --- d. 意味検索 top5（残り予算のみ・Embedding障害時は fail-open でスキップ） ---
        semantic_hits = 0
        remain_budget = max_total - used_chars
        searchable = [r for r in turn_rows if r[0] not in included_ids and r[4] and r[4] != "[]"]
        if remain_budget >= 160 and query_text.strip() and searchable and cfg.get("embedding_enabled", True) and api_key:
            q_model, q_vec = self._embed_with_fallback(api_key, query_text, "RETRIEVAL_QUERY", cfg)
            if q_vec:
                rag_norm = _normalize_for_dedup(rag_text_present)
                scored: list[tuple[float, Any]] = []
                for r in searchable:
                    if r[3] and q_model and r[3] != q_model:
                        continue
                    try:
                        t_vec = json.loads(r[4])
                    except Exception:
                        continue
                    sim = _cosine_similarity(q_vec, t_vec)
                    if sim >= min_sim and not _is_overlapping_with_rag(r[2], rag_norm):
                        scored.append((sim, r))
                scored.sort(key=lambda x: x[0], reverse=True)
                top_items = scored[:top_k]
                if top_items:
                    sem_lines: list[str] = ["### 関連する過去発言（意味検索）"]
                    sem_chars = len(sem_lines[0])
                    for sim, r in top_items:
                        role_lbl = "User" if r[1] == "user" else "Assistant"
                        line = f"- ({sim:.2f} / {role_lbl}) {_soft_clip_message(r[2], 220)}"
                        if sem_chars + len(line) + 1 > remain_budget:
                            break
                        sem_lines.append(line)
                        sem_chars += len(line) + 1
                        semantic_hits += 1
                    if semantic_hits > 0:
                        sec = "\n".join(sem_lines)
                        sections.append(sec)
                        used_chars += len(sec) + 2

        if len(sections) <= 1:
            return "", 0
        sections.append(footer)
        packet = "\n\n".join(sections)
        if len(packet) > max_total:
            packet = packet[: max_total - len(footer) - 2] + "\n" + footer
        return packet, semantic_hits

    # ------------------------------------------------------------------
    # Stage 2.5 メイン入口（リクエスト前処理＋応答後保存）
    # ------------------------------------------------------------------
    def prepare_turn(
        self,
        tagged_messages: list[dict[str, Any]],
        cfg: dict[str, Any],
        api_key: str,
        *,
        headers: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
        now_ts: float | None = None,
        sync_embed: bool = False,
    ) -> SessionBufferResult:
        """
        @title Stage 2.5 ターン前処理（論理セッション解決・保存・物理立て直し検出・復元パケット生成）
        @param tagged_messages Stage 1 タグ化済み＆Stage 2 通過済みメッセージ配列
        @param cfg router.json の session_buffer セクション
        @param api_key Google API キー（Embedding 用、空でも fail-open 動作）
        @param headers HTTP リクエストヘッダ辞書（任意）
        @param body HTTP リクエスト JSON ボディ辞書（任意）
        @param now_ts テスト用の現在時刻 UNIX 秒（省略時は time.time()）
        @param sync_embed True の場合ドキュメント Embedding を同期実行（単体テスト用）
        @returns SessionBufferResult
        """
        if not cfg.get("enabled", True):
            return SessionBufferResult()

        now = float(now_ts) if now_ts is not None else time.time()
        dialogue, rag_chars, rag_text = _extract_dialogue_messages(tagged_messages)
        if not dialogue:
            return SessionBufferResult()

        latest_user_text = ""
        for role, txt in reversed(dialogue):
            if role == "user":
                latest_user_text = txt
                break
        is_tool_continuation = bool(tagged_messages and tagged_messages[-1].get("role") == "tool")

        profile, explicit_sid = self._extract_explicit_ids(headers, body)
        prefix_hash = _compute_prefix_hash(dialogue)
        msg_count = len(dialogue)
        fallback_idle_sec = float(cfg.get("fallback_idle_minutes") or DEFAULT_FALLBACK_IDLE_MINUTES) * 60.0

        physical_reset = False
        reset_reason = ""
        archived_resume_note = ""
        used_archived_resume = False

        with self._lock, self._connect() as conn:
            self._expire_stale_sessions(conn, now, cfg)

            session_id = ""
            sess_row = None

            if explicit_sid:
                session_id = f"{profile}:{explicit_sid}"
                sess_row = conn.execute(
                    "SELECT session_id, last_active_at, last_msg_count, last_prefix_hash, physical_epoch, work_state_json, archived_summary, status "
                    "FROM logical_sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
            else:
                # フォールバック: 同一プロファイル＋無活動30分以内の最新アクティブ論理セッションへ合流
                cand = conn.execute(
                    "SELECT session_id, last_active_at, last_msg_count, last_prefix_hash, physical_epoch, work_state_json, archived_summary, status "
                    "FROM logical_sessions WHERE profile = ? AND status = 'active' AND (? - last_active_at) <= ? "
                    "ORDER BY last_active_at DESC LIMIT 1",
                    (profile, now, fallback_idle_sec),
                ).fetchone()
                if cand:
                    sess_row = cand
                    session_id = cand[0]
                else:
                    # 24時間超えアーカイブからの明示的継続依頼（「昨日の続き」等）をチェック
                    if cfg.get("resume_expired_hint", True) and _CONTINUATION_HINT_RE.search(latest_user_text):
                        exp = conn.execute(
                            "SELECT archived_summary FROM logical_sessions "
                            "WHERE profile = ? AND status = 'expired' AND archived_summary != '' "
                            "ORDER BY last_active_at DESC LIMIT 1",
                            (profile,),
                        ).fetchone()
                        if exp and exp[0]:
                            archived_resume_note = exp[0]
                            used_archived_resume = True
                            physical_reset = True
                            reset_reason = "expired_continuation_hint"
                    session_id = f"{profile}:auto-{int(now)}-{_short_hash(prefix_hash or str(now))[:6]}"

            if sess_row is None:
                ws = self._update_work_state(WorkState(), tagged_messages, latest_user_text)
                conn.execute(
                    """
                    INSERT INTO logical_sessions
                        (session_id, profile, created_at, last_active_at, last_msg_count, last_prefix_hash, physical_epoch, work_state_json, archived_summary, status)
                    VALUES (?, ?, ?, ?, ?, ?, 1, ?, '', 'active')
                    """,
                    (session_id, profile, now, now, msg_count, prefix_hash, json.dumps(ws.to_dict(), ensure_ascii=False)),
                )
            else:
                _, _last_at, prev_count, prev_prefix, prev_epoch, prev_ws_json, prev_archived, prev_status = sess_row
                if prev_status == "expired":
                    # 同一 session_id で24時間超後に再開された場合：軽量引き継ぎカードのみ1回渡して再活性化
                    if cfg.get("resume_expired_hint", True) and prev_archived:
                        archived_resume_note = prev_archived
                        used_archived_resume = True
                        physical_reset = True
                        reset_reason = "expired_session_resume"
                    ws = self._update_work_state(WorkState(), tagged_messages, latest_user_text)
                    conn.execute(
                        """
                        UPDATE logical_sessions
                        SET status = 'active', last_active_at = ?, last_msg_count = ?, last_prefix_hash = ?,
                            physical_epoch = ?, work_state_json = ?, archived_summary = ''
                        WHERE session_id = ?
                        """,
                        (now, msg_count, prefix_hash, prev_epoch + 1, json.dumps(ws.to_dict(), ensure_ascii=False), session_id),
                    )
                else:
                    # 物理セッション立て直し検出（経路 A: クライアント側の履歴リセット・圧縮）
                    has_prior_turns = conn.execute(
                        "SELECT COUNT(*) FROM session_turns WHERE session_id = ?", (session_id,)
                    ).fetchone()[0] > 0
                    if has_prior_turns and not is_tool_continuation:
                        if prev_count >= 2 and msg_count < prev_count:
                            physical_reset = True
                            reset_reason = f"msg_count_drop({prev_count}->{msg_count})"
                        elif prev_prefix and prefix_hash and prefix_hash != prev_prefix and msg_count <= 2:
                            physical_reset = True
                            reset_reason = "prefix_reset"

                    new_epoch = prev_epoch + 1 if physical_reset else prev_epoch
                    # 立て直し時はリセット前の current_task を復元パケットへ残すため、リセット質問での先行上書きを避ける
                    ws_user_hint = "" if physical_reset else latest_user_text
                    ws = self._update_work_state(WorkState.from_json(prev_ws_json or ""), tagged_messages, ws_user_hint)
                    conn.execute(
                        """
                        UPDATE logical_sessions
                        SET last_active_at = ?, last_msg_count = ?, last_prefix_hash = ?,
                            physical_epoch = ?, work_state_json = ?
                        WHERE session_id = ?
                        """,
                        (now, msg_count, prefix_hash, new_epoch, json.dumps(ws.to_dict(), ensure_ascii=False), session_id),
                    )

            # 復元パケットは「今回の最新ユーザー発話を保存する前」の過去履歴から生成する
            conn.commit()

        restore_packet = ""
        semantic_hits = 0
        if physical_reset:
            restore_packet, semantic_hits = self.build_restore_packet(
                session_id=session_id,
                query_text=latest_user_text,
                api_key=api_key,
                cfg=cfg,
                rag_chars_present=rag_chars,
                rag_text_present=rag_text,
                archived_resume_note=archived_resume_note,
            )

        # 今回のユーザー発話を保存（直近4件のハッシュ重複排除によりツール継続ターンでも取りこぼさず重複もしない）
        if latest_user_text:
            with self._lock, self._connect() as conn:
                self._insert_turn_if_new(
                    conn,
                    session_id,
                    "user",
                    latest_user_text,
                    now,
                    api_key,
                    cfg,
                    sync_embed=sync_embed,
                )
                conn.commit()

        injected_chars = len(restore_packet)
        if physical_reset and injected_chars > 0:
            print(
                f"[session-buffer] restore sid={_short_hash(session_id)} reason={reset_reason} "
                f"injected_chars={injected_chars} semantic_hits={semantic_hits}",
                flush=True,
            )

        return SessionBufferResult(
            session_id=session_id,
            profile=profile,
            physical_reset=physical_reset,
            reset_reason=reset_reason,
            restore_packet=restore_packet,
            semantic_hits=semantic_hits,
            injected_chars=injected_chars,
            used_archived_resume=used_archived_resume,
            rag_chars_present=rag_chars,
            query_text=latest_user_text,
        )

    def build_packet_for_ws_reconnect(
        self,
        prep: SessionBufferResult,
        cfg: dict[str, Any],
        api_key: str,
        *,
        rag_text_present: str = "",
    ) -> str:
        """
        @title Live WS 物理再接続（経路 B）向けの遅延復元パケット生成
        @description 経路 A で既に注入済みなら二重注入を避けて空文字を返し、
                     未注入かつ過去ターンがある時だけ復元パケットを生成してログ記録する。
        """
        if not cfg.get("enabled", True) or not prep.session_id or prep.restore_packet:
            return ""
        packet, hits = self.build_restore_packet(
            session_id=prep.session_id,
            query_text=prep.query_text,
            api_key=api_key,
            cfg=cfg,
            rag_chars_present=prep.rag_chars_present,
            rag_text_present=rag_text_present,
            exclude_latest_if_matches_query=True,
        )
        if packet:
            print(
                f"[session-buffer] ws-reconnect-restore sid={_short_hash(prep.session_id)} "
                f"injected_chars={len(packet)} semantic_hits={hits}",
                flush=True,
            )
        return packet

    def record_assistant_reply(
        self,
        session_id: str,
        assistant_text: str,
        cfg: dict[str, Any],
        api_key: str,
        *,
        now_ts: float | None = None,
        sync_embed: bool = False,
    ) -> None:
        """最終確定した assistant 応答（タグ化済み）を論理セッションへ追記する。"""
        if not cfg.get("enabled", True) or not session_id or not assistant_text:
            return
        clean, _, _ = _strip_injected_noise(assistant_text)
        if not clean:
            return
        now = float(now_ts) if now_ts is not None else time.time()
        with self._lock, self._connect() as conn:
            self._insert_turn_if_new(
                conn,
                session_id,
                "assistant",
                clean,
                now,
                api_key,
                cfg,
                sync_embed=sync_embed,
            )
            conn.execute(
                "UPDATE logical_sessions SET last_active_at = ? WHERE session_id = ?",
                (now, session_id),
            )
            conn.commit()


def inject_restore_packet_into_messages(
    messages: list[dict[str, Any]],
    restore_packet: str,
) -> list[dict[str, Any]]:
    """復元パケットを OpenAI メッセージ配列の system コンテキストへ非破壊で注入する。"""
    if not restore_packet:
        return messages
    cloned = [dict(m) for m in messages]
    if cloned and cloned[0].get("role") == "system" and isinstance(cloned[0].get("content"), str):
        cloned[0]["content"] = f"{cloned[0]['content']}\n\n{restore_packet}"
    else:
        cloned.insert(0, {"role": "system", "content": restore_packet})
    return cloned
