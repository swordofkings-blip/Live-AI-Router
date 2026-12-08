"""
@title Irodori 完了音声通知プラグイン (irodori-notify)
@description Hermes の最終回答から <say>...</say> タグを抽出して画面表示から除去し、
             Irodori 音声プレイヤー (http://127.0.0.1:18081/say) へ裏スレッドで非同期送信する。
             Live AI Router (:8086) の passthrough モードと組み合わせることで、
             Hermes へ出力される通常回答のみを一元的に音声発火できる。
"""

from __future__ import annotations

from collections import deque
import json
import logging
import os
import re
import threading
import urllib.request
from typing import Any

logger = logging.getLogger(__name__)

# Irodori ローカル読み上げプレイヤーのエンドポイント（環境変数 IRODORI_SAY_URL で変更可）
IRODORI_SAY_URL = os.environ.get("IRODORI_SAY_URL", "http://127.0.0.1:18081/say")
# 既定の再生ボイス（環境変数 IRODORI_NOTIFY_VOICE で変更可）
DEFAULT_VOICE = os.environ.get("IRODORI_NOTIFY_VOICE", "hermes")
# 許可ボイス一覧（環境変数 IRODORI_ALLOWED_VOICES にカンマ区切り指定。空なら英数字ハイフン形式を全許可）
_RAW_ALLOWED = os.environ.get("IRODORI_ALLOWED_VOICES", "").strip()
ALLOWED_VOICES: set[str] = {v.strip().lower() for v in _RAW_ALLOWED.split(",") if v.strip()}
# <say> タグが無い時のフォールバック発話は既定で無効（明示的に <say> がある時のみ再生）
DEFAULT_FALLBACK_TEXT = os.environ.get("IRODORI_NOTIFY_FALLBACK", "")
# 誤って長文がタグ内に入った場合に音声キューを圧迫しないための文字数上限
MAX_SAY_CHARS = 240
# 音声サーバーへの HTTP タイムアウト（秒）。loopback のキュー投入のみのため通常数msで返る
SAY_TIMEOUT_SEC = 2.0
# サブエージェントや自動ジョブの完了で音声が連打されないよう除外するプラットフォーム
SILENT_PLATFORMS = {"subagent", "cron", "webhook", "auxiliary", "background"}

# 回答末尾付近の <say>...</say> を抽出する正規表現（末尾に保護バッジや #prompt: ボタンが最大250文字続いても許容）
_TAIL_SAY_RE = re.compile(
    r'\s*<say(?:\s+voice=["\']?([a-zA-Z0-9_-]+)["\']?)?\s*>((?:(?!</?say\b).)*?)</say>([\s\S]{0,250})$',
    re.IGNORECASE,
)
_CODE_FENCE_RE = re.compile(r"(```[\s\S]*?```)", re.MULTILINE)
_ANY_SAY_TAG_RE = re.compile(
    r'\s*<say(?:\s+voice=["\']?[a-zA-Z0-9_-]+["\']?)?\s*>((?:(?!</?say\b).)*?)</say>\s*',
    re.DOTALL | re.IGNORECASE,
)
_ORPHAN_SAY_TAG_RE = re.compile(r"</?say(?:\s+[^>]*)?>", re.IGNORECASE)
_TRAILING_VOICE_QUOTE_RE = re.compile(
    r"(?:\s*\n+\s*>\s*🔊[^\n]*)+(\s*(?:\n+\s*>\s*(?:🛡️|⚠️)[^\n]*)*)$",
    re.MULTILINE,
)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_RAW_URL_RE = re.compile(r"https?://\S+")

# 同一 turn_id の二重発話を防ぐ直近履歴（最大64ターン保持）
_spoken_turns: deque[str] = deque(maxlen=64)
_spoken_lock = threading.Lock()


def _strip_stray_say_tags(text: str) -> str:
    """コードブロック外に残留した生 <say> タグをすべて除去する。"""
    if not text or ("<say" not in text.lower() and "</say>" not in text.lower()):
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


def _send_say_async(text: str, voice: str) -> None:
    """
    @title Irodori 非同期発話送信
    @description メインの応答返却を遅延させないよう裏スレッドで /say を呼び出す。
    @param text 読み上げるテキスト
    @param voice 再生ボイス名
    @returns None
    """
    clean = " ".join(text.split()).strip()
    if not clean:
        return
    if len(clean) > MAX_SAY_CHARS:
        clean = clean[:MAX_SAY_CHARS] + "。"
    use_voice = voice if (not ALLOWED_VOICES or voice in ALLOWED_VOICES) else DEFAULT_VOICE

    def _worker() -> None:
        try:
            payload = json.dumps({"text": clean, "voice": use_voice}, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                IRODORI_SAY_URL,
                data=payload,
                headers={"Content-Type": "application/json; charset=utf-8"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=SAY_TIMEOUT_SEC) as resp:
                resp.read()
        except Exception as exc:
            # 音声サーバー停止中でも Hermes 本体の回答には一切影響させない
            logger.debug("irodori-notify: /say failed: %s", exc)

    # --oneshot 終了時に送信途中で打ち切られないよう daemon=False にする（タイムアウト2秒で必ず終了）
    threading.Thread(target=_worker, name="irodori-notify-say", daemon=False).start()


def _on_transform_llm_output(
    *,
    response_text: str = "",
    session_id: str = "",
    model: str = "",
    platform: str = "",
    turn_id: Any = None,
    **_: Any,
) -> str | None:
    """
    @title 最終出力からの <say> 抽出および音声発火フック
    @description 最終回答のテキストから <say>...</say> を抜き取って除去し、Irodori で再生する。
    @param response_text モデルが生成した最終回答テキスト
    @param session_id セッションID
    @param model 使用モデル名
    @param platform 実行元プラットフォーム（cli / desktop / subagent 等）
    @param turn_id ターン識別子（二重発話防止に使用）
    @returns タグ除去後のテキスト（変更がない場合は None）
    """
    if not isinstance(response_text, str) or not response_text.strip():
        return None

    plat = str(platform or "").strip().lower()
    sid = str(session_id or "").strip()
    thread_name = threading.current_thread().name.lower()
    muted = os.environ.get("IRODORI_NOTIFY_MUTE", "").strip().lower() in ("1", "true", "yes")

    # 裏レビュー (background_review) は親の platform を引き継ぐが session_id が空の独立フォークで動くため除外する
    # ※ Live AI Router (:8086) は passthrough モードで音声発火を行わないため、Hermes 出力のみをここで一元処理する
    is_background_fork = (
        not sid
        or plat in SILENT_PLATFORMS
        or any(k in thread_name for k in ("review", "background", "subagent", "curator"))
        or response_text.lstrip().startswith(("Self-improvement review", "Nothing to save", "Skipped:"))
    )

    match = _TAIL_SAY_RE.search(response_text)
    spoken_text = ""
    chosen_voice = DEFAULT_VOICE
    cleaned_text: str | None = None

    if match and "```" not in (match.group(3) or ""):
        v = (match.group(1) or "").strip().lower()
        if v and (not ALLOWED_VOICES or v in ALLOWED_VOICES):
            chosen_voice = v
        spoken_text = _clean_spoken_text(match.group(2) or "")
        before = response_text[: match.start()].rstrip()
        trailing = (match.group(3) or "").strip()
        body = f"{before}\n\n{trailing}".strip() if trailing else before
        body = _TRAILING_VOICE_QUOTE_RE.sub("", _strip_stray_say_tags(body).rstrip()).rstrip()
        # 裏処理時はタグ除去のみ行い、引用行や音声は出さない
        if is_background_fork or not spoken_text:
            cleaned_text = body or response_text.strip()
        else:
            cleaned_text = f"{body}\n\n> 🔊 {spoken_text}" if body else f"> 🔊 {spoken_text}"
    else:
        # <say> タグが無い場合でも、モデルが過去履歴を模倣して末尾に `> 🔊 ...` を自書していれば救済抽出する
        m_vq = _TRAILING_VOICE_QUOTE_RE.search(response_text.rstrip()) if "🔊" in response_text else None
        if m_vq:
            quote_lines = [
                ln.strip()
                for ln in m_vq.group(0).splitlines()
                if ln.strip().startswith("> 🔊") or ln.strip().startswith(">🔊")
            ]
            last_quote = re.sub(r"^>\s*🔊\s*", "", quote_lines[-1]).strip() if quote_lines else ""
            spoken_text = _clean_spoken_text(last_quote)
            trailing_badges = (m_vq.group(1) or "").strip()
            before_vq = _strip_stray_say_tags(response_text[: m_vq.start()].rstrip())
            body = f"{before_vq}\n\n{trailing_badges}".strip() if trailing_badges else before_vq
            if is_background_fork or not spoken_text:
                cleaned_text = body or response_text.strip()
            else:
                cleaned_text = f"{body}\n\n> 🔊 {spoken_text}" if body else f"> 🔊 {spoken_text}"
        else:
            stripped = _strip_stray_say_tags(response_text)
            if stripped != response_text:
                cleaned_text = stripped
            if DEFAULT_FALLBACK_TEXT and not is_background_fork:
                spoken_text = DEFAULT_FALLBACK_TEXT

    if not muted and spoken_text and not is_background_fork:
        turn_key = f"{session_id}:{turn_id}" if turn_id is not None else ""
        should_speak = True
        if turn_key:
            with _spoken_lock:
                if turn_key in _spoken_turns:
                    should_speak = False
                else:
                    _spoken_turns.append(turn_key)
        if should_speak:
            _send_say_async(spoken_text, chosen_voice)

    return cleaned_text


def register(ctx: Any) -> None:
    """
    @title プラグイン登録エントリポイント
    @description hold_stream=True を指定し、ストリーミング中も <say> タグが画面に露出しないようにする。
    @param ctx Hermes PluginContext
    @returns None
    """
    ctx.register_hook("transform_llm_output", _on_transform_llm_output, hold_stream=True)
