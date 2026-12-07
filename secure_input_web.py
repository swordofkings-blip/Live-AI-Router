"""
@title クロスプラットフォーム ワンタイム Web セキュア入力画面 (secure_input_web.py)
@description Windows / macOS / Linux のいずれでも動くローカルループバック限定のセキュアタグ登録 UI。
             使い捨てワンタイムトークン（有効期限5分・1回送信で即失効）を検証し、
             入力値を crypto_store で暗号化して tags.json へ直接保存する（実値はログ・AIに一切出さない）。
"""

from __future__ import annotations

import html
import ipaddress
import json
from pathlib import Path
import secrets
import time
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from crypto_store import atomic_write_json, current_scheme_name, encrypt_secret

# ワンタイムトークンの有効期限（秒: 5分）と最大同時保持数
TOKEN_TTL_SEC = 300.0
MAX_ACTIVE_TOKENS = 32

_tokens: dict[str, dict[str, Any]] = {}


def _is_loopback(request: Request) -> bool:
    host = ((request.client.host if request.client else "") or "").strip().lower()
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or (isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None and ip.ipv4_mapped.is_loopback)
    except ValueError:
        return False


def _evict_if_full() -> None:
    """M-9 対策: トークン上限超過時は全消去せず最も古い1件のみ追い出す（DoS 防止）。"""
    while len(_tokens) >= MAX_ACTIVE_TOKENS:
        oldest = min(_tokens.items(), key=lambda kv: kv[1].get("exp", 0.0))[0]
        _tokens.pop(oldest, None)


def _cleanup_tokens() -> None:
    now = time.monotonic()
    expired = [k for k, v in _tokens.items() if v.get("exp", 0.0) < now]
    for k in expired:
        _tokens.pop(k, None)


def _normalize_tag(raw: str) -> str:
    t = "".join((raw or "").split()).strip() or "<機密情報>"
    if not t.startswith("<"):
        t = "<" + t
    if not t.endswith(">"):
        t = t + ">"
    return t


def _save_encrypted_tag(
    tags_path: Path,
    tag_name: str,
    entry_type: str,
    secret_value: str,
    allow_tool_decrypt: bool = False,
) -> str:
    """tags.json へ OS 暗号化済みエントリを保存する（平文はディスクへ一切書かない）。"""
    scheme, protected_b64 = encrypt_secret(secret_value)
    tags_path.parent.mkdir(parents=True, exist_ok=True)

    entries: list[dict[str, Any]] = []
    if tags_path.is_file():
        doc = json.loads(tags_path.read_text(encoding="utf-8")) or {}
        if not isinstance(doc, dict):
            raise ValueError("tags.json の形式が不正です。")
        for it in doc.get("entries") or []:
            if isinstance(it, dict) and it.get("tag") != tag_name:
                entries.append(it)

    entries.append({
        "type": entry_type if entry_type in ("address", "phone", "literal") else "literal",
        "scheme": scheme,
        "protected_b64": protected_b64,
        "tag": tag_name,
        "allow_tool_decrypt": bool(allow_tool_decrypt),
    })
    out_doc = {"encryption": current_scheme_name(), "entries": entries}
    atomic_write_json(tags_path, out_doc, restrict_mode=True)
    return scheme


def create_secure_input_router(
    get_tags_path: Callable[[], Path],
    is_enabled: Callable[[], bool] | None = None,
) -> APIRouter:
    """FastAPI ルーターを生成して返す。"""
    router = APIRouter()

    def _guard_enabled() -> None:
        if is_enabled is not None and not is_enabled():
            raise HTTPException(status_code=404, detail="secure_input_ui is disabled in router.json")

    @router.post("/internal/secure-input/session")
    async def create_session(request: Request):
        _guard_enabled()
        if not _is_loopback(request):
            raise HTTPException(status_code=403, detail="Loopback only")
        _cleanup_tokens()
        _evict_if_full()

        body = await request.json() if await request.body() else {}
        tag = _normalize_tag(str(body.get("tag") or "<自宅の住所>"))
        entry_type = str(body.get("type") or "address").strip().lower()
        if entry_type not in ("address", "phone", "literal"):
            entry_type = "literal"
        mask = bool(body.get("mask", False))

        token = secrets.token_urlsafe(24)
        _tokens[token] = {
            "tag": tag,
            "type": entry_type,
            "mask": mask,
            "exp": time.monotonic() + TOKEN_TTL_SEC,
        }
        base = str(request.base_url).rstrip("/")
        return JSONResponse({
            "ok": True,
            "token": token,
            "url": f"{base}/secure-input?token={token}",
            "expires_in_sec": int(TOKEN_TTL_SEC),
        })

    @router.get("/secure-input", response_class=HTMLResponse)
    async def render_form(
        request: Request,
        token: str = "",
        tag: str = "",
        type: str = "",
        mask: bool = False,
    ):
        _guard_enabled()
        if not _is_loopback(request):
            raise HTTPException(status_code=403, detail="Loopback only")
        _cleanup_tokens()
        # URL 直クリック（token 未指定）時はループバック限定でワンタイムトークンを自動発行して遷移する
        if not token:
            _evict_if_full()
            norm_tag = _normalize_tag(tag or "<パスワード>")
            norm_type = (type or "literal").strip().lower()
            if norm_type not in ("address", "phone", "literal"):
                norm_type = "literal"
            new_token = secrets.token_urlsafe(24)
            _tokens[new_token] = {
                "tag": norm_tag,
                "type": norm_type,
                "mask": bool(mask or norm_type == "literal"),
                "exp": time.monotonic() + TOKEN_TTL_SEC,
            }
            return RedirectResponse(url=f"/secure-input?token={new_token}", status_code=302)
        meta = _tokens.get(token)
        if not meta:
            return HTMLResponse(
                "<!doctype html><html lang='ja'><meta charset='utf-8'>"
                "<body style='font-family:sans-serif;background:#111;color:#eee;padding:40px;'>"
                "<h2>トークンが無効または期限切れです</h2>"
                "<p>この入力画面は使い捨て（有効期限5分）です。もう一度 Hermes から開いてください。</p>"
                "</body></html>",
                status_code=400,
            )

        tag_esc = html.escape(meta["tag"])
        tok_esc = html.escape(token)
        sel_addr = "selected" if meta["type"] == "address" else ""
        sel_phone = "selected" if meta["type"] == "phone" else ""
        sel_lit = "selected" if meta["type"] == "literal" else ""
        input_type = "password" if meta["mask"] else "text"
        chk_mask = "checked" if meta["mask"] else ""
        chk_tool_dec = "checked" if meta["type"] == "address" else ""
        scheme = html.escape(current_scheme_name())

        page = f"""<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>セキュアタグ登録コンテナ（ローカル専用）</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; background:#0f172a; color:#e2e8f0; display:flex; align-items:center; justify-content:center; min-height:100vh; margin:0; }}
  .card {{ background:#1e293b; border:1px solid #334155; border-radius:14px; padding:28px; width:min(480px, 92vw); box-shadow:0 12px 36px rgba(0,0,0,.45); }}
  h1 {{ font-size:1.15rem; margin:0 0 8px; color:#f8fafc; }}
  .note {{ font-size:.82rem; color:#94a3b8; line-height:1.5; margin:0 0 18px; background:#0f172a; padding:10px 12px; border-radius:8px; border:1px solid #334155; }}
  label {{ display:block; font-size:.85rem; margin:12px 0 4px; color:#cbd5e1; }}
  input[type=text], input[type=password], select {{ width:100%; box-sizing:border-box; padding:10px 12px; border-radius:8px; border:1px solid #475569; background:#0f172a; color:#f8fafc; font-size:.95rem; }}
  .row {{ display:grid; grid-template-columns: 2fr 1fr; gap:10px; }}
  .chk {{ display:flex; align-items:center; gap:8px; margin-top:10px; font-size:.85rem; color:#cbd5e1; }}
  button {{ margin-top:18px; width:100%; padding:11px; border:none; border-radius:8px; background:#10b981; color:#052e16; font-weight:700; font-size:.95rem; cursor:pointer; }}
  button:hover {{ background:#34d399; }}
  .msg {{ margin-top:14px; font-size:.9rem; line-height:1.5; }}
</style>
</head>
<body>
<div class="card">
  <h1>🔒 セキュアタグ登録コンテナ</h1>
  <p class="note">入力内容は AI・チャット履歴・外部サーバーへ一切送信されません。<br>ローカル PC 上で <b>{scheme}</b> 暗号化して <code>tags.json</code> へ直接保存します。</p>
  <form id="f">
    <input type="hidden" name="token" value="{tok_esc}" />
    <div class="row">
      <div>
        <label>タグ名</label>
        <input type="text" name="tag" value="{tag_esc}" required />
      </div>
      <div>
        <label>種別</label>
        <select name="type">
          <option value="address" {sel_addr}>address (住所揺れ対応)</option>
          <option value="phone" {sel_phone}>phone (電話番号揺れ対応)</option>
          <option value="literal" {sel_lit}>literal (英数大小・全半角対応)</option>
        </select>
      </div>
    </div>
    <label>保護したい実値</label>
    <input id="val" type="{input_type}" name="value" placeholder="ここに入力（AIには非公開）" autocomplete="off" required autofocus />
    <label class="chk"><input id="mask" type="checkbox" {chk_mask} /> 入力文字を伏せ字（●）で隠す</label>
    <label class="chk"><input id="allow_tool_decrypt" type="checkbox" {chk_tool_dec} /> ツール実行時のローカル展開を許可する（天気・地図検索など／パスワード等は OFF 推奨）</label>
    <button type="submit">暗号化してローカル登録</button>
  </form>
  <div id="msg" class="msg"></div>
</div>
<script>
const valEl = document.getElementById('val');
const typeEl = document.querySelector('select[name="type"]');
const decEl = document.getElementById('allow_tool_decrypt');
document.getElementById('mask').addEventListener('change', e => {{ valEl.type = e.target.checked ? 'password' : 'text'; }});
typeEl.addEventListener('change', e => {{ decEl.checked = (e.target.value === 'address'); }});
document.getElementById('f').addEventListener('submit', async e => {{
  e.preventDefault();
  const fd = new FormData(e.target);
  const res = await fetch('/secure-input', {{
    method: 'POST',
    headers: {{ 'Content-Type': 'application/json', 'X-Router-Requested-With': '1' }},
    body: JSON.stringify({{
      token: fd.get('token'),
      tag: fd.get('tag'),
      type: fd.get('type'),
      value: fd.get('value'),
      allow_tool_decrypt: decEl.checked
    }})
  }});
  const data = await res.json();
  const msg = document.getElementById('msg');
  if (data.ok) {{
    valEl.value = '';
    msg.style.color = '#34d399';
    msg.textContent = '✓ ' + data.message + ' このタブを閉じて大丈夫です。';
    e.target.querySelector('button').disabled = true;
  }} else {{
    msg.style.color = '#f87171';
    msg.textContent = 'エラー: ' + (data.detail || data.message || '登録に失敗しました');
  }}
}});
</script>
</body>
</html>"""
        return HTMLResponse(page)

    @router.post("/secure-input")
    async def submit_secret(request: Request):
        _guard_enabled()
        if not _is_loopback(request):
            raise HTTPException(status_code=403, detail="Loopback only")
        _cleanup_tokens()
        body = await request.json()
        token = str(body.get("token") or "")
        # 1回使用したら即座に失効（リプレイ防止）
        meta = _tokens.pop(token, None)
        if not meta:
            raise HTTPException(status_code=400, detail="トークンが無効または使用済みです。")

        tag = _normalize_tag(str(body.get("tag") or meta["tag"]))
        entry_type = str(body.get("type") or meta["type"]).strip().lower()
        secret_value = str(body.get("value") or "").strip()
        raw_allow = body.get("allow_tool_decrypt")
        allow_tool_decrypt = bool(raw_allow) if isinstance(raw_allow, bool) else (entry_type == "address")
        if not secret_value:
            raise HTTPException(status_code=400, detail="入力値が空です。")

        scheme = _save_encrypted_tag(
            get_tags_path(), tag, entry_type, secret_value, allow_tool_decrypt=allow_tool_decrypt
        )
        print(
            f"[secure-input] registered tag={tag} type={entry_type} allow_tool_decrypt={allow_tool_decrypt} scheme={scheme}",
            flush=True,
        )
        return JSONResponse({
            "ok": True,
            "tag": tag,
            "type": entry_type,
            "scheme": scheme,
            "message": f"セキュアタグ {tag} を {scheme} で暗号化登録しました（実値は非公開）。",
        })

    return router
