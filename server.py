"""
@title Live AI Router (OpenAI互換 5段パイプラインゲートウェイ)
@description
  Stage 1: Python 機械的セキュアタグ化 (secure_tags.py / 案A: 完全片道)
  Stage 2: ローカル OpenJev PII 最終ガード (local_pii_guard.py / 未マスク個人情報検知で送信中止)
  Stage 3: Google Decisions API 交通整理ルーター (decision_router.py / router.yaml で設定変更可)
  Stage 4: AI バックエンド実行 (live_backend.py / openai_backend.py)
  Stage 5: Irodori-TTS (<say>) オン／オフ切替 (irodori_say.py)
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import urlparse
import uuid
from typing import Any, AsyncIterator, Callable

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
import httpx
import uvicorn

from anthropic_backend import call_anthropic
from api_key_store import get_api_key
from decision_router import decide_route
from gemini_image_backend import call_gemini_image
from irodori_say import (
    _strip_stray_say_tags,
    _strip_trailing_voice_quotes,
    is_background_request,
    process_say_output,
    say_system_instruction,
    speak_and_format_say,
)
from live_backend import GeminiLiveBackend
from local_pii_guard import check_pii_locally
from openai_backend import call_openai_compat
from secure_input_web import create_secure_input_router
from secure_tags import SecureTagger
from session_buffer import (
    SessionBuffer,
    SessionBufferResult,
    inject_restore_packet_into_messages,
)
from settings_web import create_settings_router

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("SECURE_ROUTER_CONFIG", str(BASE_DIR / "router.json")))
API_KEYS_PATH = BASE_DIR / "api_keys.json"
GENERATED_DIR = BASE_DIR / "generated"

app = FastAPI(title="Live AI Router (OpenAI-Compatible)")


def _is_loopback_ip(host: str) -> bool:
    """127.0.0.1 / ::1 / ::ffff:127.0.0.1 / localhost を正しくループバック判定する。"""
    h = (host or "").strip().lower()
    if h == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(h)
        if ip.is_loopback:
            return True
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            return ip.ipv4_mapped.is_loopback
    except ValueError:
        return False
    return False


def _is_loopback_host_header(raw_host: str) -> bool:
    """Host ヘッダが 127.0.0.1 / localhost / [::1] であることを検証する（DNS Rebinding 対策）。"""
    h = (raw_host or "").strip().lower()
    if not h:
        return False
    if h.startswith("[::1]"):
        rest = h[5:]
        return rest == "" or (rest.startswith(":") and rest[1:].isdigit())
    name = h.split(":", 1)[0]
    return name in ("127.0.0.1", "localhost")


def _redact_secret_text(text: str, *secrets_to_hide: str) -> str:
    out = re.sub(r"(key=)[^&\s\"']+", r"\1***", str(text))
    for s in secrets_to_hide:
        if s:
            out = out.replace(s, "***")
    return out


@app.middleware("http")
async def _enforce_loopback_middleware(request: Request, call_next):
    """
    ループバック制限（IP + Host ヘッダによる DNS Rebinding 対策）と
    管理 API (/internal/*, /secure-input) への CSRF 検証を適用する。
    """
    cfg = _load_config()
    path = request.url.path or ""
    is_mgmt = path.startswith(("/settings", "/secure-input", "/internal/"))
    enforce_lb = is_mgmt or bool((cfg.get("server") or {}).get("loopback_only", True))

    if enforce_lb:
        client_ip = (request.client.host if request.client else "") or ""
        if not _is_loopback_ip(client_ip):
            return JSONResponse(
                status_code=403,
                content={"detail": "Access denied: loopback (127.0.0.1) only"},
            )
        host_hdr = request.headers.get("host", "")
        if host_hdr and not _is_loopback_host_header(host_hdr):
            return JSONResponse(
                status_code=403,
                content={"detail": "Access denied: invalid Host header (DNS rebinding protection)"},
            )

    # C-2 対策: 管理 API の更新系メソッドに対する CSRF / Content-Type / Origin / Sec-Fetch-Site 検証
    if is_mgmt and request.method.upper() in ("POST", "PUT", "PATCH", "DELETE"):
        origin = request.headers.get("origin", "").strip()
        sec_fetch_site = request.headers.get("sec-fetch-site", "").strip().lower()
        if origin:
            parsed = urlparse(origin)
            if parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
                return JSONResponse(status_code=403, content={"detail": "CSRF blocked: invalid Origin"})
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            return JSONResponse(status_code=403, content={"detail": "CSRF blocked: cross-site request"})
        # ブラウザからの更新系リクエストにはカスタムヘッダ (プリフライト強制) を要求する
        if origin or sec_fetch_site:
            if request.headers.get("x-router-requested-with") != "1":
                return JSONResponse(status_code=403, content={"detail": "CSRF blocked: missing X-Router-Requested-With"})
        if request.method.upper() in ("POST", "PUT", "PATCH"):
            ct = request.headers.get("content-type", "").lower()
            if not ct.startswith("application/json"):
                return JSONResponse(status_code=415, content={"detail": "Content-Type must be application/json"})

    return await call_next(request)


def _get_tags_path() -> Path:
    cfg = _load_config()
    st_cfg = cfg.get("secure_tags") or {}
    tags_rel = str(st_cfg.get("tags_file") or "tags.json")
    return Path(tags_rel) if Path(tags_rel).is_absolute() else (BASE_DIR / tags_rel)


def _is_secure_input_ui_enabled() -> bool:
    cfg = _load_config()
    return bool((cfg.get("secure_input_ui") or {}).get("enabled", True))


_cfg_cache: dict[str, Any] = {}
_cfg_mtime: float = 0.0
_tagger: SecureTagger | None = None
_live_backend: GeminiLiveBackend | None = None
_session_buffer: SessionBuffer | None = None
_session_buffer_path: Path | None = None


def _load_config() -> dict[str, Any]:
    """router.json が未作成なら router.example.json から初期化し、更新時は自動で再読み込みする。"""
    global _cfg_cache, _cfg_mtime, _tagger, _live_backend, _session_buffer, _session_buffer_path
    if not CONFIG_PATH.is_file():
        example = BASE_DIR / "router.example.json"
        if example.is_file():
            CONFIG_PATH.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
            print(f"[router] initialized {CONFIG_PATH} from {example.name}", flush=True)
    mtime = CONFIG_PATH.stat().st_mtime if CONFIG_PATH.is_file() else 0.0
    if _cfg_cache and mtime == _cfg_mtime:
        return _cfg_cache
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8")) if CONFIG_PATH.is_file() else {}
    except Exception as exc:
        print(f"[router] failed to parse {CONFIG_PATH} ({exc}); keeping previous config", flush=True)
        return _cfg_cache if _cfg_cache else {}
    _cfg_cache = raw if isinstance(raw, dict) else {}
    _cfg_mtime = mtime

    st_cfg = _cfg_cache.get("secure_tags") or {}
    tags_rel = str(st_cfg.get("tags_file") or "tags.json")
    tags_path = Path(tags_rel) if Path(tags_rel).is_absolute() else (BASE_DIR / tags_rel)
    _tagger = SecureTagger(
        tags_path=tags_path,
        mode=str(st_cfg.get("mode") or "one_way"),
        enable_builtin_patterns=bool(st_cfg.get("enable_builtin_patterns", True)),
    )

    live_cfg = ((_cfg_cache.get("backends") or {}).get("live") or {})
    max_age = int(live_cfg.get("session_max_age_sec") or 480)
    ws_timeout = int(live_cfg.get("ws_timeout_sec") or 90)
    if _live_backend is None:
        _live_backend = GeminiLiveBackend(session_max_age_sec=max_age, ws_timeout_sec=ws_timeout)
    else:
        _live_backend._session_max_age_sec = max_age
        _live_backend._ws_timeout_sec = ws_timeout

    sb_cfg = _cfg_cache.get("session_buffer") or {}
    sb_rel = str(sb_cfg.get("db_file") or "session_buffer.db")
    sb_path = Path(sb_rel) if Path(sb_rel).is_absolute() else (BASE_DIR / sb_rel)
    if _session_buffer is None or _session_buffer_path != sb_path:
        _session_buffer = SessionBuffer(sb_path)
        _session_buffer_path = sb_path
    return _cfg_cache


def _load_env_var(cfg: dict[str, Any], names: tuple[str, ...]) -> str:
    """環境変数または router.json 指定の .env からキーを読み込む。"""
    for k in names:
        val = os.environ.get(k, "").strip()
        if val:
            return val
    env_file = str((cfg.get("server") or {}).get("env_file") or "")
    p = Path(env_file) if env_file else (BASE_DIR / ".env")
    if p.is_file():
        for raw in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() in names:
                cleaned = v.strip().strip('"').strip("'")
                if cleaned:
                    return cleaned
    return ""


def _load_google_env_key(cfg: dict[str, Any]) -> str:
    return _load_env_var(cfg, ("GEMINI_API_KEY", "GOOGLE_API_KEY"))


def _load_google_api_key(cfg: dict[str, Any]) -> str:
    """暗号化保管庫 ("google") を優先し、無ければ環境変数 / .env から Google API キーを取得する。"""
    stored = get_api_key(API_KEYS_PATH, "google")
    if stored:
        return stored
    return _load_google_env_key(cfg)


def _resolve_backend_api_key(cfg: dict[str, Any], backend_name: str, backend_cfg: dict[str, Any]) -> str:
    """バックエンド別の API キーを暗号化保管庫 → 環境変数/.env の順で安全に解決する。"""
    stored = get_api_key(API_KEYS_PATH, backend_name)
    if stored:
        return stored
    btype = str(backend_cfg.get("type") or "")
    if btype in ("gemini_live", "gemini_image"):
        return _load_google_api_key(cfg)
    key_env = str(backend_cfg.get("api_key_env") or "").strip()
    if key_env:
        return _load_env_var(cfg, (key_env,))
    return ""


app.include_router(create_secure_input_router(_get_tags_path, is_enabled=_is_secure_input_ui_enabled))
app.include_router(
    create_settings_router(
        lambda: CONFIG_PATH,
        _load_config,
        lambda: API_KEYS_PATH,
        has_google_env_key=lambda c: bool(_load_google_env_key(c)),
    )
)


def _local_ui_system_instruction(cfg: dict[str, Any]) -> str:
    """設定画面・セキュア入力コンテナの呼び出し指示を自動生成する（SOUL.md/AGENTS.md の編集不要）。"""
    srv = cfg.get("server") or {}
    port = int(os.environ.get("SECURE_ROUTER_PORT") or srv.get("port") or 8086)
    base_url = f"http://127.0.0.1:{port}"
    open_settings_py = (BASE_DIR / "open_settings.py").as_posix()
    open_secure_py = (BASE_DIR / "open_secure_input.py").as_posix()
    parts = [
        f"[Live AI Router ローカルUI] ユーザーから「設定出して」「設定画面を開いて」と頼まれたら、"
        f"コマンド文字列はチャットに貼らず、terminal ツールがあれば `python \"{open_settings_py}\"` を実行してブラウザを開き、"
        f"ツールが無ければ {base_url}/settings を案内すること。"
    ]
    if bool((cfg.get("secure_input_ui") or {}).get("enabled", True)):
        parts.append(
            f"「セキュアコンテナ出して」「住所・パスワード・電話番号を登録したい」と頼まれたら生の機密情報をチャット欄へ打たせず、"
            f"terminal ツールがあれば `python \"{open_secure_py}\"` を実行し、無ければ {base_url}/secure-input を案内すること。"
        )
    st_cfg = cfg.get("secure_tags") or {}
    if st_cfg.get("enabled", True) and st_cfg.get("decrypt_in_tool_calls", True) and _tagger is not None:
        dec_tags = _tagger.list_decryptable_tag_names()
        if dec_tags:
            tags_csv = "・".join(dec_tags)
            parts.append(
                f"ツール展開可能な登録済みセキュアタグ: {tags_csv}（天気・地図・検索等のツール引数にタグ名のまま渡せば、"
                f"ローカル実行直前に実値へ安全に展開されるため、ユーザーへ生の値を聞き直さずタグ名をそのまま使うこと）。"
            )
    return " ".join(parts)


def _messages_request_say_tag(messages: list[dict[str, Any]]) -> bool:
    """クライアント（Hermes SOUL.md 等）のシステムプロンプトが <say> タグを要求しているか判定する。"""
    for m in messages:
        if m.get("role") != "system":
            continue
        c = m.get("content")
        if isinstance(c, str) and "<say>" in c.lower():
            return True
        if isinstance(c, list):
            for it in c:
                if isinstance(it, dict) and isinstance(it.get("text"), str) and "<say>" in it["text"].lower():
                    return True
    return False


def _inject_hint_into_messages(messages: list[dict[str, Any]], hint: str, say_inst: str) -> list[dict[str, Any]]:
    """OpenAI 互換バックエンド向けに Router ヒントと補助指示を非破壊で差し込み、過去履歴の `> 🔊` 模倣を防ぐ。"""
    cloned: list[dict[str, Any]] = []
    for m in messages:
        item = dict(m)
        # 過去 assistant 応答末尾の `> 🔊 ...` を除去し、ローカルモデルが <say> の代わりに `> 🔊` を模倣するのを防ぐ
        if item.get("role") == "assistant" and isinstance(item.get("content"), str) and "🔊" in item["content"]:
            item["content"] = _strip_trailing_voice_quotes(item["content"])
        cloned.append(item)
    if say_inst:
        if cloned and cloned[0].get("role") == "system" and isinstance(cloned[0].get("content"), str):
            cloned[0]["content"] = f"{say_inst}\n\n{cloned[0]['content']}"
        else:
            cloned.insert(0, {"role": "system", "content": say_inst})
    if hint and cloned and cloned[-1].get("role") == "user":
        c = cloned[-1].get("content")
        if isinstance(c, str):
            cloned[-1]["content"] = f"{c}\n{hint}"
    return cloned


def _build_sse_chunk(
    cid: str,
    created: int,
    model: str,
    *,
    content: str | None = None,
    reasoning: str | None = None,
    tool_calls: list[dict[str, Any]] | None = None,
    finish_reason: str | None = None,
) -> str:
    delta: dict[str, Any] = {}
    if reasoning:
        delta["reasoning_content"] = reasoning
    if content:
        delta["content"] = content
    if tool_calls:
        delta["tool_calls"] = tool_calls
    obj = {
        "id": cid,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"


def _make_response(
    *,
    stream: bool,
    model: str,
    content: str = "",
    reasoning: str = "",
    tool_calls: list[dict[str, Any]] | None = None,
    finish_reason: str = "stop",
):
    cid = f"chatcmpl-{uuid.uuid4().hex[:16]}"
    created = int(time.time())
    if stream:
        async def _gen() -> AsyncIterator[str]:
            if reasoning:
                yield _build_sse_chunk(cid, created, model, reasoning=reasoning)
            if tool_calls:
                indexed_calls = [
                    (dict(tc, index=idx) if isinstance(tc, dict) and "index" not in tc else tc)
                    for idx, tc in enumerate(tool_calls)
                ]
                yield _build_sse_chunk(cid, created, model, tool_calls=indexed_calls)
                yield _build_sse_chunk(cid, created, model, finish_reason="tool_calls")
            else:
                if content:
                    yield _build_sse_chunk(cid, created, model, content=content)
                yield _build_sse_chunk(cid, created, model, finish_reason=finish_reason)
            yield "data: [DONE]\n\n"

        return StreamingResponse(_gen(), media_type="text/event-stream")

    msg: dict[str, Any] = {"role": "assistant", "content": content or None}
    if reasoning:
        msg["reasoning_content"] = reasoning
    if tool_calls:
        msg["tool_calls"] = tool_calls
        finish_reason = "tool_calls"
    return JSONResponse({
        "id": cid,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "message": msg, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    })


@app.get("/")
async def root_redirect():
    """初回アクセス時は設定画面へ誘導する。"""
    return RedirectResponse(url="/settings", status_code=302)


async def _probe_http_urls(urls: list[str], timeout_sec: float = 1.2) -> dict[str, Any]:
    """指定 URL 候補 (http/https 限定) へ軽量 GET を送り、稼働可否と応答時間(ms)を返す。"""
    last_err = ""
    last_ms = 0
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_sec)) as client:
        for url in urls:
            if not url.lower().startswith(("http://", "https://")):
                last_err = "invalid_scheme"
                continue
            t0 = time.perf_counter()
            try:
                resp = await client.get(url)
                elapsed = int((time.perf_counter() - t0) * 1000)
                if resp.status_code < 500:
                    return {
                        "reachable": True,
                        "status_code": resp.status_code,
                        "latency_ms": elapsed,
                    }
                last_err = f"HTTP {resp.status_code}"
                last_ms = elapsed
            except Exception as exc:
                last_err = type(exc).__name__
                last_ms = int((time.perf_counter() - t0) * 1000)
    return {
        "reachable": False,
        "latency_ms": last_ms,
        "error": last_err or "unreachable",
    }


@app.get("/health")
async def health(probe: bool = False):
    cfg = _load_config()
    backends = list((cfg.get("backends") or {}).keys())
    pii_cfg = cfg.get("local_pii_guard") or {}
    tts_cfg = cfg.get("irodori_tts") or {}
    pii_enabled = bool(pii_cfg.get("enabled", True))
    tts_enabled = bool(tts_cfg.get("enabled", False))

    payload: dict[str, Any] = {
        "status": "ok",
        "secure_tags": bool((cfg.get("secure_tags") or {}).get("enabled", True)),
        "secure_tags_mode": (cfg.get("secure_tags") or {}).get("mode", "one_way"),
        "local_pii_guard": pii_enabled,
        "session_buffer": bool((cfg.get("session_buffer") or {}).get("enabled", True)),
        "decision_router": bool((cfg.get("decision_router") or {}).get("enabled", True)),
        "backends": backends,
        "irodori_tts": tts_enabled,
        "has_google_api_key": bool(_load_google_api_key(cfg)),
    }

    if probe:
        async def _probe_pii() -> dict[str, Any]:
            if not pii_enabled:
                return {"enabled": False, "reachable": False}
            base = str(pii_cfg.get("base_url") or "http://127.0.0.1:8087/v1").rstrip("/")
            root = base[:-3] if base.endswith("/v1") else base
            res = await _probe_http_urls([f"{root}/health", f"{base}/models"])
            res["enabled"] = True
            return res

        async def _probe_tts() -> dict[str, Any]:
            if not tts_enabled:
                return {"enabled": False, "reachable": False}
            say_url = str(tts_cfg.get("say_url") or "http://127.0.0.1:18081/say").rstrip("/")
            root = say_url[:-4] if say_url.endswith("/say") else say_url
            res = await _probe_http_urls([f"{root}/health"])
            res["enabled"] = True
            return res

        pii_probe, tts_probe = await asyncio.gather(_probe_pii(), _probe_tts())
        payload["probes"] = {
            "local_pii_guard": pii_probe,
            "irodori_tts": tts_probe,
        }

    return payload


@app.get("/v1/models")
async def list_models():
    cfg = _load_config()
    backends = cfg.get("backends") or {}
    now = int(time.time())
    data = [{"id": "auto", "object": "model", "created": now, "owned_by": "live-ai-router"}]
    for bname in backends:
        data.append({"id": bname, "object": "model", "created": now, "owned_by": "live-ai-router"})
    return {"object": "list", "data": data}


async def _execute_backend(
    cfg: dict[str, Any],
    backend_name: str,
    backend_cfg: dict[str, Any],
    tagged_messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    reasoning_effort: str | None,
    router_hint: str,
    say_inst: str,
    enable_say: bool = False,
    restore_packet_provider: Callable[[], str] | None = None,
) -> tuple[list[str], list[str], list[str], list[dict[str, Any]], str, str]:
    """指定バックエンドを実行し (content_parts, reasoning_parts, say_parts, tool_calls, finish_reason, served_model) を返す。"""
    backend_type = str(backend_cfg.get("type") or "gemini_live")
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    say_parts: list[str] = []
    out_tool_calls: list[dict[str, Any]] = []
    finish_reason = "stop"
    served_model = str(backend_cfg.get("model") or backend_name)

    if backend_type == "gemini_live":
        live_key = _resolve_backend_api_key(cfg, backend_name, backend_cfg)
        if not live_key:
            raise RuntimeError("Google API キーが未設定です。")
        assert _live_backend is not None
        primary_model = str(backend_cfg.get("model") or "gemini-4-live")
        fallback_models = list(backend_cfg.get("fallback_models") or [primary_model])
        async for ev in _live_backend.run_turn(
            api_key=live_key,
            primary_model=primary_model,
            fallback_models=fallback_models,
            messages=tagged_messages,
            openai_tools=tools,
            reasoning_effort=reasoning_effort,
            router_hint=router_hint,
            say_instruction=say_inst,
            enable_say=enable_say,
            restore_packet_provider=restore_packet_provider,
        ):
            etype = ev.get("type")
            if etype == "reasoning":
                reasoning_parts.append(str(ev.get("text") or ""))
            elif etype == "text":
                content_parts.append(str(ev.get("text") or ""))
            elif etype == "say":
                say_parts.append(str(ev.get("text") or ""))
            elif etype == "tool_calls":
                out_tool_calls = ev.get("tool_calls") or []
                finish_reason = "tool_calls"
    elif backend_type in ("openai_compat", "openai_compatible"):
        fwd_msgs = _inject_hint_into_messages(tagged_messages, router_hint, say_inst)
        resolved_key = _resolve_backend_api_key(cfg, backend_name, backend_cfg)
        res = await call_openai_compat(
            backend_cfg, fwd_msgs, tools, reasoning_effort, resolved_api_key=resolved_key
        )
        if res["content"]:
            content_parts.append(res["content"])
        if res["reasoning"]:
            reasoning_parts.append(res["reasoning"])
        out_tool_calls = res["tool_calls"]
        finish_reason = res["finish_reason"]
        served_model = res["model"]
    elif backend_type == "anthropic":
        fwd_msgs = _inject_hint_into_messages(tagged_messages, router_hint, say_inst)
        anth_key = _resolve_backend_api_key(cfg, backend_name, backend_cfg)
        res = await call_anthropic(backend_cfg, fwd_msgs, tools, resolved_api_key=anth_key)
        if res["content"]:
            content_parts.append(res["content"])
        if res["reasoning"]:
            reasoning_parts.append(res["reasoning"])
        out_tool_calls = res["tool_calls"]
        finish_reason = res["finish_reason"]
        served_model = res["model"]
    elif backend_type == "gemini_image":
        img_key = _resolve_backend_api_key(cfg, backend_name, backend_cfg)
        res = await call_gemini_image(img_key, backend_cfg, tagged_messages, GENERATED_DIR)
        if res["content"]:
            content_parts.append(res["content"])
        served_model = res["model"]
    else:
        raise RuntimeError(f"Unsupported backend type: {backend_type}")

    return content_parts, reasoning_parts, say_parts, out_tool_calls, finish_reason, served_model


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    cfg = _load_config()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON request body")
    raw_messages = body.get("messages") or []
    tools = body.get("tools")
    stream = bool(body.get("stream", False))
    req_model = str(body.get("model") or "auto").strip()
    reasoning_effort = body.get("reasoning_effort") or (body.get("reasoning") or {}).get("effort")
    req_max_tokens = body.get("max_tokens") or body.get("max_completion_tokens")

    # ------------------------------------------------------------------
    # Stage 1: Python 機械的セキュアタグ化
    # ------------------------------------------------------------------
    st_cfg = cfg.get("secure_tags") or {}
    current_turn_tags: list[str] = []
    if st_cfg.get("enabled", True) and _tagger is not None:
        if raw_messages and raw_messages[-1].get("role") == "user":
            _, current_turn_tags = _tagger.tag_messages([raw_messages[-1]])
        tagged_messages, applied_tags = _tagger.tag_messages(raw_messages)
        if applied_tags:
            print(f"[secure-tags] applied={applied_tags}", flush=True)
    else:
        tagged_messages = raw_messages

    tts_cfg = cfg.get("irodori_tts") or {}
    tts_mode = str(tts_cfg.get("mode") or "router").strip().lower()
    client_wants_say = _messages_request_say_tag(tagged_messages)
    is_bg = is_background_request(
        tagged_messages,
        tools=tools,
        stream=stream,
        max_tokens=req_max_tokens,
        response_format=body.get("response_format"),
    )

    # ------------------------------------------------------------------
    # Stage 2: ローカル Qwen3Guard PII 最終ガード（未マスク個人情報検知で送信中止）
    # ------------------------------------------------------------------
    known_tags = _tagger.list_known_tag_names() if _tagger is not None else []
    pii_res = await check_pii_locally(tagged_messages, cfg.get("local_pii_guard") or {}, known_tags=known_tags)
    if pii_res.blocked:
        pii_suppress = is_bg or (tts_mode == "passthrough" and not client_wants_say)
        blocked_text = process_say_output(
            f"{pii_res.reason_ja}\n\n<say>個人情報が含まれていたので、送信しませんでした。</say>",
            tts_cfg,
            suppress_speech=pii_suppress,
        )
        return _make_response(stream=stream, model="local-pii-guard", content=blocked_text)

    google_key = _load_google_api_key(cfg)

    # ------------------------------------------------------------------
    # Stage 2.5: 論理セッション維持バッファ（Stage 1 タグ化済み・Stage 2 通過済みテキストのみ対象、fail-open）
    # ------------------------------------------------------------------
    sb_cfg = cfg.get("session_buffer") or {}
    sb_res = SessionBufferResult()
    effective_messages = tagged_messages
    ws_restore_provider: Callable[[], str] | None = None
    if not is_bg and sb_cfg.get("enabled", True) and _session_buffer is not None:
        try:
            sb_res = await asyncio.to_thread(
                _session_buffer.prepare_turn,
                tagged_messages,
                sb_cfg,
                google_key,
                headers=dict(request.headers),
                body=body,
            )
            if sb_res.restore_packet:
                effective_messages = inject_restore_packet_into_messages(tagged_messages, sb_res.restore_packet)
            else:
                _sb_ref = _session_buffer
                ws_restore_provider = lambda: _sb_ref.build_packet_for_ws_reconnect(sb_res, sb_cfg, google_key)
        except Exception as exc:
            print(f"[session-buffer] prepare fail-open ({type(exc).__name__})", flush=True)

    # ------------------------------------------------------------------
    # Stage 3: Google Decisions API 交通整理ルーター（フェイルオープン）
    # ------------------------------------------------------------------
    backends_cfg = cfg.get("backends") or {}
    available_backends = list(backends_cfg.keys())
    if not available_backends:
        raise HTTPException(status_code=500, detail="router.json に backends が定義されていません。")

    router_cfg = cfg.get("decision_router") or {}
    default_backend = str(router_cfg.get("default_backend") or available_backends[0])
    if default_backend not in backends_cfg:
        default_backend = available_backends[0]

    # クライアントが明示的にバックエンド名を指定した場合は Decisions API 呼び出しと自動フォールバックを省略
    explicit_backend = req_model if req_model in backends_cfg else ""
    decision = (
        None
        if explicit_backend
        else await decide_route(google_key, tagged_messages, router_cfg, available_backends)
    )
    chosen_name = explicit_backend or (decision.target_backend if decision else default_backend)
    router_hint = decision.hint_line if decision else ""

    backend_cfg = backends_cfg[chosen_name]
    say_parts = [_local_ui_system_instruction(cfg)]
    if tts_mode == "passthrough":
        # passthrough 時: Hermes (SOUL.md) 等 <say> を明示要求する通常会話のみ say を許可し、ルーター側からの重複注入はしない
        enable_say = client_wants_say and not is_bg
    else:
        enable_say = bool(tts_cfg.get("enabled", False)) and not is_bg
        if enable_say:
            s_inst = say_system_instruction(tts_cfg)
            if s_inst:
                say_parts.append(s_inst)
    say_inst = "\n\n".join(p for p in say_parts if p)

    # ------------------------------------------------------------------
    # Stage 4: 選択されたバックエンドの実行（自動振り分け時の障害は既定バックエンドへフォールバック）
    # ------------------------------------------------------------------
    fallback_notice = ""
    try:
        content_parts, reasoning_parts, explicit_say_parts, out_tool_calls, finish_reason, served_model = await _execute_backend(
            cfg,
            chosen_name,
            backend_cfg,
            effective_messages,
            tools,
            reasoning_effort,
            router_hint,
            say_inst,
            enable_say=enable_say,
            restore_packet_provider=ws_restore_provider,
        )
    except Exception as first_exc:
        safe_first = _redact_secret_text(str(first_exc), google_key)
        can_fallback = (
            not explicit_backend
            and bool(router_cfg.get("fallback_to_default_on_error", True))
            and chosen_name != default_backend
            and default_backend in backends_cfg
        )
        if not can_fallback:
            raise HTTPException(status_code=502, detail=f"Backend ({chosen_name}) error: {safe_first}") from first_exc
        print(
            f"[router] backend '{chosen_name}' failed ({safe_first}) -> falling back to '{default_backend}'",
            flush=True,
        )
        try:
            content_parts, reasoning_parts, explicit_say_parts, out_tool_calls, finish_reason, served_model = await _execute_backend(
                cfg,
                default_backend,
                backends_cfg[default_backend],
                effective_messages,
                tools,
                reasoning_effort,
                router_hint,
                say_inst,
                enable_say=enable_say,
                restore_packet_provider=ws_restore_provider,
            )
            fallback_notice = f"> ⚠️ `{chosen_name}` が応答しなかったため `{default_backend}` へ自動フォールバックしました"
        except Exception as second_exc:
            safe_second = _redact_secret_text(str(second_exc), google_key)
            raise HTTPException(
                status_code=502,
                detail=f"Backend ({chosen_name}) failed and fallback ({default_backend}) also failed: {safe_second}",
            ) from second_exc

    # ------------------------------------------------------------------
    # Stage 4.5: 許可済みセキュアタグのツール引数ローカル展開（クラウドには実値を出さない）
    # ------------------------------------------------------------------
    if out_tool_calls and st_cfg.get("enabled", True) and st_cfg.get("decrypt_in_tool_calls", True) and _tagger is not None:
        allowlist = st_cfg.get("decrypt_tool_allowlist")
        out_tool_calls, expanded_tags = _tagger.decrypt_tool_calls(
            out_tool_calls,
            tool_allowlist=allowlist if isinstance(allowlist, list) else None,
        )
        if expanded_tags:
            print(f"[secure-tags] decrypted_for_tool_calls={expanded_tags}", flush=True)

    # ------------------------------------------------------------------
    # Stage 5: Irodori-TTS (<say> / 構造化 say) 処理（オン／オフ切替）＋保護バッジ付与
    # ------------------------------------------------------------------
    final_content = "".join(content_parts).strip()
    final_reasoning = "\n\n".join(p for p in reasoning_parts if p).strip()
    explicit_say = " ".join(p for p in explicit_say_parts if p).strip()
    if final_content and not out_tool_calls:
        # Stage 2.5: 確定した assistant 応答を（必ず Stage 1 タグ化済み・<say> 除去済みの状態で）セッションバッファへ記録
        if not is_bg and sb_cfg.get("enabled", True) and _session_buffer is not None and sb_res.session_id:
            try:
                safe_assistant = _strip_trailing_voice_quotes(_strip_stray_say_tags(final_content))
                if st_cfg.get("enabled", True) and _tagger is not None:
                    tagged_a, _ = _tagger.tag_messages([{"role": "assistant", "content": safe_assistant}])
                    safe_assistant = str(tagged_a[0].get("content") or "") if tagged_a else safe_assistant
                await asyncio.to_thread(
                    _session_buffer.record_assistant_reply,
                    sb_res.session_id,
                    safe_assistant,
                    sb_cfg,
                    google_key,
                )
            except Exception as exc:
                print(f"[session-buffer] record fail-open ({type(exc).__name__})", flush=True)
        say_suppress = is_bg or (tts_mode == "passthrough" and not client_wants_say)
        if tts_mode == "passthrough":
            # passthrough 時: 保護バッジ等を先に付けてから末尾に <say> を配置し、Hermes (irodori-notify) で確実に拾わせる
            if current_turn_tags and st_cfg.get("show_replaced_badge", True):
                tags_str = "・".join(current_turn_tags)
                badge = f"> 🛡️ {tags_str}が含まれていたので置き換えておきました"
                final_content = f"{final_content}\n\n{badge}"
            if fallback_notice:
                final_content = f"{final_content}\n\n{fallback_notice}"
            if explicit_say:
                final_content = speak_and_format_say(final_content, explicit_say, tts_cfg, suppress_speech=say_suppress)
            else:
                final_content = process_say_output(final_content, tts_cfg, suppress_speech=say_suppress)
        else:
            if explicit_say:
                final_content = speak_and_format_say(final_content, explicit_say, tts_cfg, suppress_speech=say_suppress)
            else:
                final_content = process_say_output(final_content, tts_cfg, suppress_speech=say_suppress)
            if current_turn_tags and st_cfg.get("show_replaced_badge", True):
                tags_str = "・".join(current_turn_tags)
                badge = f"> 🛡️ {tags_str}が含まれていたので置き換えておきました"
                final_content = f"{final_content}\n\n{badge}"
            if fallback_notice:
                final_content = f"{final_content}\n\n{fallback_notice}"

    return _make_response(
        stream=stream,
        model=served_model,
        content=final_content,
        reasoning=final_reasoning,
        tool_calls=out_tool_calls or None,
        finish_reason=finish_reason,
    )


if __name__ == "__main__":
    cfg = _load_config()
    srv = cfg.get("server") or {}
    host = str(os.environ.get("SECURE_ROUTER_HOST") or srv.get("host") or "127.0.0.1")
    port = int(os.environ.get("SECURE_ROUTER_PORT") or srv.get("port") or 8086)
    uvicorn.run(app, host=host, port=port, log_level="info")
