"""
@title Live AI Router ローカル Web 設定画面 (settings_web.py)
@description ループバック限定 (127.0.0.1) で router.json の全スイッチ・Stage 3 バックエンド＆
             振り分け条件・Irodori 音声設定を GUI から編集・即時反映する。
             API キーは router.json には一切書かず、api_keys.json へ OS 暗号化で分離保存し、
             ブラウザには「登録済み／未登録」の状態のみ返す（書き込み専用）。
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from api_key_store import delete_api_key, list_key_status, set_api_key
from crypto_store import atomic_write_json, current_scheme_name
import ipaddress


def _is_loopback(request: Request) -> bool:
    host = ((request.client.host if request.client else "") or "").strip().lower()
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or (isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None and ip.ipv4_mapped.is_loopback)
    except ValueError:
        return False


def _strip_plaintext_keys(cfg: dict[str, Any]) -> dict[str, Any]:
    """防御的サニタイズ: router.json 内に平文 api_key が混入しないよう除去する。"""
    cloned = copy.deepcopy(cfg)
    backends = cloned.get("backends")
    if isinstance(backends, dict):
        for bcfg in backends.values():
            if isinstance(bcfg, dict):
                bcfg.pop("api_key", None)
    return cloned


def create_settings_router(
    get_config_path: Callable[[], Path],
    load_config: Callable[[], dict[str, Any]],
    get_api_keys_path: Callable[[], Path],
    has_google_env_key: Callable[[dict[str, Any]], bool] | None = None,
) -> APIRouter:
    """設定画面用の FastAPI ルーターを生成する。"""
    router = APIRouter()

    @router.get("/internal/settings")
    async def get_settings_json(request: Request):
        if not _is_loopback(request):
            raise HTTPException(status_code=403, detail="Loopback only")
        return JSONResponse(_strip_plaintext_keys(load_config()))

    @router.post("/internal/settings")
    async def save_settings_json(request: Request):
        if not _is_loopback(request):
            raise HTTPException(status_code=403, detail="Loopback only")
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="不正な JSON です。")
        if not isinstance(body, dict) or not isinstance(body.get("backends"), dict) or not body["backends"]:
            raise HTTPException(status_code=400, detail="backends が空または不正なフォーマットです。")
        sanitized = _strip_plaintext_keys(body)
        cfg_path = get_config_path()
        atomic_write_json(cfg_path, sanitized)
        load_config()
        print(f"[settings] updated {cfg_path}", flush=True)
        return JSONResponse({"ok": True, "message": "router.json を保存し、即時反映しました。"})

    @router.get("/internal/api-keys")
    async def get_api_keys_status(request: Request):
        if not _is_loopback(request):
            raise HTTPException(status_code=403, detail="Loopback only")
        cfg = load_config()
        env_ok = bool(has_google_env_key(cfg)) if has_google_env_key else False
        return JSONResponse({
            "scheme": current_scheme_name(),
            "keys": list_key_status(get_api_keys_path()),
            "google_env_available": env_ok,
        })

    @router.post("/internal/api-keys")
    async def save_api_key(request: Request):
        if not _is_loopback(request):
            raise HTTPException(status_code=403, detail="Loopback only")
        body = await request.json()
        key_id = str(body.get("key_id") or "").strip()
        raw_key = str(body.get("api_key") or "").strip()
        if not key_id or not raw_key:
            raise HTTPException(status_code=400, detail="key_id と api_key は必須です。")
        scheme = set_api_key(get_api_keys_path(), key_id, raw_key)
        print(f"[api-keys] stored encrypted key_id={key_id} scheme={scheme}", flush=True)
        return JSONResponse({"ok": True, "key_id": key_id, "scheme": scheme})

    @router.delete("/internal/api-keys/{key_id}")
    async def remove_api_key(request: Request, key_id: str):
        if not _is_loopback(request):
            raise HTTPException(status_code=403, detail="Loopback only")
        deleted = delete_api_key(get_api_keys_path(), key_id)
        print(f"[api-keys] deleted key_id={key_id} existed={deleted}", flush=True)
        return JSONResponse({"ok": True, "deleted": deleted})

    @router.get("/settings", response_class=HTMLResponse)
    async def render_settings_page(request: Request):
        if not _is_loopback(request):
            raise HTTPException(status_code=403, detail="Loopback only")

        page = """<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Live AI Router 設定</title>
<style>
  body { font-family: system-ui, -apple-system, sans-serif; background:#0f172a; color:#e2e8f0; margin:0; padding:24px; }
  .wrap { max-width:860px; margin:0 auto; }
  h1 { font-size:1.35rem; margin:0 0 6px; color:#f8fafc; }
  .sub { font-size:.85rem; color:#94a3b8; margin:0 0 20px; }
  .card { background:#1e293b; border:1px solid #334155; border-radius:12px; padding:18px 20px; margin-bottom:16px; }
  .card h2 { font-size:1rem; margin:0 0 12px; color:#38bdf8; }
  label.toggle { display:flex; align-items:center; gap:10px; margin:8px 0; font-size:.92rem; cursor:pointer; }
  .field { margin:10px 0; }
  .field label { display:block; font-size:.82rem; color:#cbd5e1; margin-bottom:4px; }
  input[type=text], input[type=password], select, textarea { width:100%; box-sizing:border-box; padding:8px 10px; border-radius:8px; border:1px solid #475569; background:#0f172a; color:#f8fafc; font-size:.9rem; font-family:inherit; }
  textarea { font-size:.86rem; min-height:66px; }
  .row { display:grid; grid-template-columns:1fr 1fr; gap:12px; }
  .row3 { display:grid; grid-template-columns:1fr 1fr 1fr; gap:10px; }
  .key-row { display:flex; gap:8px; align-items:center; }
  .key-row input { flex:1; }
  .badge { display:inline-block; padding:2px 8px; border-radius:999px; font-size:.75rem; font-weight:700; }
  .badge-ok { background:#064e3b; color:#6ee7b7; border:1px solid #10b981; }
  .badge-env { background:#1e3a8a; color:#93c5fd; border:1px solid #3b82f6; }
  .badge-none { background:#334155; color:#cbd5e1; }
  .badge-err { background:#7f1d1d; color:#fecaca; border:1px solid #ef4444; }
  .health-bar { display:flex; flex-wrap:wrap; align-items:center; gap:8px; margin-bottom:16px; padding:12px 14px; background:#1e293b; border:1px solid #334155; border-radius:10px; font-size:.84rem; }
  .backend-item { background:#0f172a; border:1px solid #334155; border-radius:10px; padding:14px; margin:12px 0; }
  .backend-head { display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:10px; }
  .backend-head strong { color:#f8fafc; font-size:.95rem; }
  .presets { display:flex; flex-wrap:wrap; gap:8px; margin-top:10px; }
  .actions { display:flex; gap:10px; margin-top:16px; }
  button { padding:8px 14px; border:none; border-radius:8px; font-weight:700; font-size:.86rem; cursor:pointer; }
  .btn-save { background:#10b981; color:#052e16; flex:1; padding:11px 18px; font-size:.94rem; }
  .btn-save:hover { background:#34d399; }
  .btn-sec { background:#334155; color:#e2e8f0; }
  .btn-sec:hover { background:#475569; }
  .btn-key { background:#0284c7; color:#f0f9ff; white-space:nowrap; }
  .btn-key:hover { background:#0ea5e9; }
  .btn-del { background:#7f1d1d; color:#fecaca; white-space:nowrap; }
  .btn-del:hover { background:#991b1b; }
  .note { font-size:.78rem; color:#94a3b8; margin:4px 0 0; }
  #status { margin-top:12px; font-size:.9rem; min-height:1.4em; }
</style>
</head>
<body>
<div class="wrap">
  <h1>⚙️ Live AI Router 設定</h1>
  <p class="sub">保存すると <code>router.json</code> に書き込まれ、再起動なしで即座に反映されます。</p>

  <div class="health-bar">
    <span>稼働状況:</span>
    <span id="hb_router" class="badge badge-ok">🟢 Router</span>
    <span id="hb_key" class="badge badge-none">Google Key 確認中</span>
    <span id="hb_pii" class="badge badge-none">Stage 2 確認中</span>
    <span id="hb_tts" class="badge badge-none">Stage 5 確認中</span>
    <button class="btn-sec" type="button" style="margin-left:auto;padding:4px 10px;font-size:.78rem;" onclick="refreshHealth()">🔄 死活再確認</button>
  </div>

  <div class="card">
    <h2>🔑 暗号化 API キー保管庫（router.json と完全分離）</h2>
    <p class="note" style="margin-bottom:10px;">
      暗号化方式: <strong id="enc_scheme">読込中...</strong> ／ キー本体は OS 暗号化で <code>api_keys.json</code> にのみ保存され、画面や <code>router.json</code> には二度と表示されません。
    </p>
    <div class="field">
      <label>Google API キー（Live API / Decisions API / Nano Banana 画像生成で共通利用） <span id="google_key_badge" class="badge badge-none">確認中</span></label>
      <div class="key-row">
        <input id="google_key_input" type="password" autocomplete="off" placeholder="変更・新規登録するときのみ入力（空欄なら現状維持）" />
        <button class="btn-key" type="button" onclick="saveEncryptedKey('google', 'google_key_input')">🔒 暗号化保存</button>
        <button class="btn-del" type="button" onclick="deleteEncryptedKey('google')">削除</button>
      </div>
    </div>
  </div>

  <div class="card">
    <h2>🛡️ ネットワーク・アクセス制限</h2>
    <label class="toggle"><input id="srv_loopback" type="checkbox" /> 127.0.0.1（この PC 自身）以外からの接続を拒否する（推奨）</label>
    <p class="note">※ OFF にした場合でも、設定画面・APIキー保管庫・セキュア入力画面は常に 127.0.0.1 限定で保護されます。</p>
  </div>

  <div class="card">
    <h2>Stage 1: 機械的セキュアタグ化</h2>
    <label class="toggle"><input id="st_enabled" type="checkbox" /> セキュアタグ化を有効にする</label>
    <label class="toggle"><input id="st_builtin" type="checkbox" /> 組み込みルール（APIキー・パスワード・カード番号等）を有効にする</label>
    <label class="toggle"><input id="st_badge" type="checkbox" /> 置換時に「🛡️ 〜が含まれていたので置き換えておきました」を表示する</label>
    <label class="toggle"><input id="st_tool_dec" type="checkbox" /> ツール実行直前に許可済みセキュアタグ（住所等）をローカル展開する（パスワード等は既定で非展開）</label>
    <label class="toggle"><input id="ui_enabled" type="checkbox" /> ワンタイム Web セキュア入力画面を有効にする</label>
    <button class="btn-sec" id="btn_open_tag" type="button" style="margin-top:8px;">🔒 新しいセキュアタグを登録する</button>
  </div>

  <div class="card">
    <h2>Stage 2: ローカル PII 最終ガード</h2>
    <label class="toggle"><input id="pii_enabled" type="checkbox" /> ローカル PII ガード（Qwen3Guard-4B 等）を有効にする</label>
    <div class="row">
      <div class="field">
        <label>厳格度 (strict_level)</label>
        <select id="pii_strict">
          <option value="balanced">balanced（実値がある時のみブロック・推奨）</option>
          <option value="strict">strict（グレーゾーンも全てブロック）</option>
        </select>
      </div>
      <div class="field">
        <label>モデル名</label>
        <input id="pii_model" type="text" />
      </div>
    </div>
    <div class="field">
      <label>ローカル接続先 URL</label>
      <input id="pii_url" type="text" />
    </div>
  </div>

  <div class="card">
    <h2>Stage 2.5: Session Buffer（論理セッション維持）</h2>
    <p class="note">
      Gemini Live の約8分ごとの物理セッション立て直しをまたいで、訂正（pinned）・作業状態・直近会話・意味検索を自動復元します。Stage 1 タグ化済みテキストのみを専用 SQLite に保持し、Embedding 障害時は fail-open で会話を止めません。
    </p>
    <label class="toggle"><input id="sb_enabled" type="checkbox" /> Session Buffer（物理立て直し時の文脈復元）を有効にする</label>
    <label class="toggle"><input id="sb_embed_enabled" type="checkbox" /> Embedding 意味検索（top5）を有効にする（OFF 時は pinned + 作業状態 + 直近会話のみ）</label>
    <label class="toggle"><input id="sb_resume_expired" type="checkbox" /> 無活動24時間超過後の再開時に軽量引き継ぎ参考メモ（最大7日保持）を添える</label>
    <div class="row">
      <div class="field">
        <label>第一候補 Embedding モデル (primary_embed_model)</label>
        <input id="sb_primary_embed" type="text" placeholder="models/gemini-embedding-2" />
      </div>
      <div class="field">
        <label>フォールバック Embedding モデル (fallback_embed_model)</label>
        <input id="sb_fallback_embed" type="text" placeholder="models/gemini-embedding-001" />
      </div>
    </div>
    <div class="row">
      <div class="field">
        <label>復元パケット予算字数 (目安 2400〜4000)</label>
        <input id="sb_max_chars" type="number" min="1200" max="6000" step="100" />
      </div>
      <div class="field">
        <label>直近原文メッセージ数 (既定 6＝3往復)</label>
        <input id="sb_recent_turns" type="number" min="2" max="16" step="1" />
      </div>
    </div>
    <div class="row">
      <div class="field">
        <label>論理セッション期限（時間・既定 24）</label>
        <input id="sb_expire_hours" type="number" min="1" max="168" step="1" />
      </div>
      <div class="field">
        <label>フォールバック合流無活動時間（分・既定 30）</label>
        <input id="sb_fallback_idle" type="number" min="5" max="240" step="5" />
      </div>
    </div>
  </div>

  <div class="card">
    <h2>Stage 3 &amp; 4: 交通整理ルーター &amp; AI バックエンド</h2>
    <label class="toggle"><input id="dr_enabled" type="checkbox" /> Decisions API ルーターを有効にする（OFF 時は常にデフォルトバックエンドへ送信）</label>
    <label class="toggle"><input id="dr_fallback" type="checkbox" /> 振り分け先バックエンドが障害・応答不能のとき、デフォルトバックエンドへ自動フォールバックする（推奨）</label>
    <div class="row">
      <div class="field">
        <label>デフォルトバックエンド</label>
        <select id="dr_default"></select>
      </div>
      <div class="field">
        <label>全体振り分け指示 (routing_instructions)</label>
        <input id="dr_inst" type="text" />
      </div>
    </div>

    <div id="backends_list"></div>

    <div class="presets">
      <button class="btn-sec" type="button" onclick="addPreset('coding')">＋ コーディング用 (DeepSeek / OpenAI互換)</button>
      <button class="btn-sec" type="button" onclick="addPreset('claude')">＋ Claude (Anthropic 直叩き)</button>
      <button class="btn-sec" type="button" onclick="addPreset('image_gen')">＋ 画像生成 (Nano Banana / Gemini Image)</button>
      <button class="btn-sec" type="button" onclick="addPreset('custom')">＋ 空のバックエンドを追加</button>
    </div>
  </div>

  <div class="card">
    <h2>Stage 5: Irodori-TTS 音声通知</h2>
    <label class="toggle"><input id="tts_enabled" type="checkbox" /> 音声通知（&lt;say&gt; タグ読み上げ）を有効にする</label>
    <label class="toggle"><input id="tts_quote" type="checkbox" /> 読み上げた文をチャットに「&gt; 🔊 〜」で表示する</label>
    <div class="row">
      <div class="field">
        <label>声 (voice)</label>
        <input id="tts_voice" type="text" />
      </div>
      <div class="field">
        <label>Irodori 読み上げエンドポイント</label>
        <input id="tts_url" type="text" />
      </div>
    </div>
  </div>

  <div class="actions">
    <button class="btn-save" id="btn_save" type="button">💾 設定を保存して即時反映</button>
    <button class="btn-sec" id="btn_reload" type="button">↻ 再読み込み</button>
  </div>
  <div id="status"></div>
</div>

<script>
let currentCfg = {};
let keyStatus = { scheme: '', keys: {}, google_env_available: false };
let backendRows = [];

const $ = (id) => document.getElementById(id);
const setStatus = (msg, ok = true) => {
  $('status').style.color = ok ? '#34d399' : '#f87171';
  $('status').textContent = msg;
};

function escHtml(s) {
  return String(s || '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');
}

function renderKeyBadge(keyId, isGoogleType) {
  const info = (keyStatus.keys || {})[keyId];
  if (info && info.stored) {
    return `<span class="badge badge-ok">暗号化保存済み (${escHtml(info.scheme)})</span>`;
  }
  if (isGoogleType) {
    const gStored = (keyStatus.keys || {}).google && (keyStatus.keys || {}).google.stored;
    if (gStored) return `<span class="badge badge-ok">Google共通キー利用</span>`;
    if (keyStatus.google_env_available) return `<span class="badge badge-env">.env / 環境変数から利用</span>`;
  }
  return `<span class="badge badge-none">未登録</span>`;
}

function updateGoogleBadge() {
  $('enc_scheme').textContent = keyStatus.scheme || 'unknown';
  const gInfo = (keyStatus.keys || {}).google;
  const el = $('google_key_badge');
  if (gInfo && gInfo.stored) {
    el.className = 'badge badge-ok';
    el.textContent = `暗号化保存済み (${gInfo.scheme})`;
  } else if (keyStatus.google_env_available) {
    el.className = 'badge badge-env';
    el.textContent = '.env / 環境変数から利用可能';
  } else {
    el.className = 'badge badge-none';
    el.textContent = '未登録';
  }
}

function syncDefaultSelect(preferred) {
  const sel = $('dr_default');
  const prev = preferred || sel.value;
  sel.innerHTML = '';
  backendRows.forEach((b) => {
    if (!b.id) return;
    const opt = document.createElement('option');
    opt.value = b.id;
    opt.textContent = b.id;
    sel.appendChild(opt);
  });
  if (prev && backendRows.some((b) => b.id === prev)) sel.value = prev;
}

function renderBackends() {
  const wrap = $('backends_list');
  wrap.innerHTML = '';
  backendRows.forEach((b, idx) => {
    const isGoogle = (b.type === 'gemini_live' || b.type === 'gemini_image');
    const div = document.createElement('div');
    div.className = 'backend-item';
    div.innerHTML = `
      <div class="backend-head">
        <strong>バックエンド #${idx + 1}: ${escHtml(b.id || '(新規)')}</strong>
        <button class="btn-del" type="button" onclick="removeBackend(${idx})" ${backendRows.length <= 1 ? 'disabled style="opacity:.4"' : ''}>削除</button>
      </div>
      <div class="row3">
        <div class="field">
          <label>バックエンド ID（英数字）</label>
          <input type="text" value="${escHtml(b.id)}" oninput="updateRow(${idx},'id',this.value)" placeholder="例: coding, image_gen" />
        </div>
        <div class="field">
          <label>種別 (type)</label>
          <select onchange="updateRow(${idx},'type',this.value); renderBackends();">
            <option value="gemini_live" ${b.type==='gemini_live'?'selected':''}>gemini_live (Gemini Live API)</option>
            <option value="openai_compat" ${b.type==='openai_compat'||b.type==='openai_compatible'?'selected':''}>openai_compat (DeepSeek / OpenAI互換)</option>
            <option value="anthropic" ${b.type==='anthropic'?'selected':''}>anthropic (Claude ネイティブ API)</option>
            <option value="gemini_image" ${b.type==='gemini_image'?'selected':''}>gemini_image (Nano Banana 画像生成)</option>
          </select>
        </div>
        <div class="field">
          <label>モデル名 (model)</label>
          <input type="text" value="${escHtml(b.model)}" oninput="updateRow(${idx},'model',this.value)" placeholder="例: deepseek-chat" />
        </div>
      </div>
      ${b.type === 'gemini_live' ? `
      <div class="field">
        <label>フォールバックモデル一覧（1行に1モデル・上から順に試行）</label>
        <textarea oninput="updateRow(${idx},'fallback_models_text',this.value)" placeholder="gemini-4-live&#10;gemini-3.8-live&#10;gemini-3.8-live-extended-thinking&#10;gemini-3.1-flash-live-preview">${escHtml(b.fallback_models_text)}</textarea>
      </div>` : ''}
      ${b.type === 'openai_compat' || b.type === 'openai_compatible' ? `
      <div class="row">
        <div class="field">
          <label>Base URL</label>
          <input type="text" value="${escHtml(b.base_url)}" oninput="updateRow(${idx},'base_url',this.value)" placeholder="https://api.deepseek.com/v1" />
        </div>
        <div class="field">
          <label>環境変数名フォールバック（任意）</label>
          <input type="text" value="${escHtml(b.api_key_env)}" oninput="updateRow(${idx},'api_key_env',this.value)" placeholder="DEEPSEEK_API_KEY" />
        </div>
      </div>` : ''}
      ${b.type === 'anthropic' ? `
      <div class="row">
        <div class="field">
          <label>Base URL（通常は空欄 = https://api.anthropic.com）</label>
          <input type="text" value="${escHtml(b.base_url)}" oninput="updateRow(${idx},'base_url',this.value)" placeholder="https://api.anthropic.com" />
        </div>
        <div class="field">
          <label>環境変数名フォールバック（任意）</label>
          <input type="text" value="${escHtml(b.api_key_env)}" oninput="updateRow(${idx},'api_key_env',this.value)" placeholder="ANTHROPIC_API_KEY" />
        </div>
      </div>` : ''}
      ${b.type === 'gemini_image' ? `
      <div class="field">
        <label>画像保存先フォルダ（空欄なら live-ai-router/generated）</label>
        <input type="text" value="${escHtml(b.output_dir)}" oninput="updateRow(${idx},'output_dir',this.value)" placeholder="./generated" />
      </div>` : ''}
      <div class="field">
        <label>振り分け条件（日本語で「どんな発話をここに回すか」）</label>
        <textarea oninput="updateRow(${idx},'criteria',this.value)" placeholder="例: プログラムの実装・バグ修正・コードレビュー。">${escHtml(b.criteria)}</textarea>
      </div>
      <div class="field">
        <label>このバックエンド専用 API キー ${renderKeyBadge(b.id, isGoogle)}</label>
        <div class="key-row">
          <input id="bkey_${idx}" type="password" autocomplete="off" placeholder="${isGoogle ? '空欄なら上の Google 共通キーを使用' : '暗号化保存する API キーを入力'}" />
          <button class="btn-key" type="button" onclick="saveEncryptedKey(backendRows[${idx}].id, 'bkey_${idx}')">🔒 暗号化保存</button>
          <button class="btn-del" type="button" onclick="deleteEncryptedKey(backendRows[${idx}].id)">キー削除</button>
        </div>
      </div>
    `;
    wrap.appendChild(div);
  });
  syncDefaultSelect();
}

function updateRow(idx, field, val) {
  backendRows[idx][field] = val;
  if (field === 'id') syncDefaultSelect();
}

function removeBackend(idx) {
  if (backendRows.length <= 1) return;
  backendRows.splice(idx, 1);
  renderBackends();
}

function addPreset(kind) {
  if (kind === 'coding') {
    backendRows.push({
      id: 'coding',
      type: 'openai_compat',
      model: 'deepseek-chat',
      base_url: 'https://api.deepseek.com/v1',
      api_key_env: 'DEEPSEEK_API_KEY',
      output_dir: '',
      criteria: 'プログラムの実装・バグ修正・リファクタリング・コードレビュー・SQLやスクリプト作成。',
      extra: {},
    });
  } else if (kind === 'claude') {
    backendRows.push({
      id: 'claude',
      type: 'anthropic',
      model: 'claude-sonnet-4-20250514',
      base_url: '',
      api_key_env: 'ANTHROPIC_API_KEY',
      output_dir: '',
      criteria: '長文の設計・執筆・複雑なコードレビューや精密な分析を求めている。',
      extra: {},
    });
  } else if (kind === 'image_gen') {
    backendRows.push({
      id: 'image_gen',
      type: 'gemini_image',
      model: 'gemini-2.5-flash-image',
      base_url: '',
      api_key_env: '',
      output_dir: '',
      criteria: 'イラスト・写真・アイコン・図解などの画像生成を求めている。',
      extra: {},
    });
  } else {
    backendRows.push({
      id: 'backend_' + (backendRows.length + 1),
      type: 'openai_compat',
      model: '',
      base_url: '',
      api_key_env: '',
      output_dir: '',
      criteria: '',
      extra: {},
    });
  }
  renderBackends();
}

async function refreshKeyStatus() {
  const res = await fetch('/internal/api-keys');
  keyStatus = await res.json();
  updateGoogleBadge();
  renderBackends();
}

async function saveEncryptedKey(keyId, inputId) {
  const kid = (keyId || '').trim();
  const val = ($(inputId).value || '').trim();
  if (!kid) { setStatus('先にバックエンド ID を入力してください。', false); return; }
  if (!val) { setStatus('API キーを入力してください。', false); return; }
  const res = await fetch('/internal/api-keys', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Router-Requested-With': '1' },
    body: JSON.stringify({ key_id: kid, api_key: val }),
  });
  const data = await res.json();
  if (!res.ok) { setStatus('❌ ' + (data.detail || '保存に失敗しました'), false); return; }
  $(inputId).value = '';
  setStatus(`🔒 ${kid} の API キーを ${data.scheme} で暗号化保存しました（画面には再表示されません）。`, true);
  await refreshKeyStatus();
}

async function deleteEncryptedKey(keyId) {
  const kid = (keyId || '').trim();
  if (!kid) return;
  await fetch('/internal/api-keys/' + encodeURIComponent(kid), {
    method: 'DELETE',
    headers: { 'X-Router-Requested-With': '1' },
  });
  setStatus(`🗑 ${kid} の暗号化 API キーを削除しました。`, true);
  await refreshKeyStatus();
}

async function refreshHealth() {
  try {
    const res = await fetch('/health?probe=1');
    const h = await res.json();
    const kEl = $('hb_key');
    kEl.className = h.has_google_api_key ? 'badge badge-ok' : 'badge badge-err';
    kEl.textContent = h.has_google_api_key ? '🟢 Google Key' : '🔴 Google Key 未登録';

    const p = (h.probes || {}).local_pii_guard || {};
    const pEl = $('hb_pii');
    if (!p.enabled) { pEl.className = 'badge badge-none'; pEl.textContent = '⚪ Stage 2 (OFF)'; }
    else if (p.reachable) { pEl.className = 'badge badge-ok'; pEl.textContent = `🟢 Stage 2 (${p.latency_ms}ms)`; }
    else { pEl.className = 'badge badge-err'; pEl.textContent = '🔴 Stage 2 未起動'; }

    const t = (h.probes || {}).irodori_tts || {};
    const tEl = $('hb_tts');
    if (!t.enabled) { tEl.className = 'badge badge-none'; tEl.textContent = '⚪ Stage 5 (OFF)'; }
    else if (t.reachable) { tEl.className = 'badge badge-ok'; tEl.textContent = `🟢 Stage 5 (${t.latency_ms}ms)`; }
    else { tEl.className = 'badge badge-err'; tEl.textContent = '🔴 Stage 5 未起動'; }
  } catch (e) {
    $('hb_router').className = 'badge badge-err';
    $('hb_router').textContent = '🔴 Router 応答なし';
  }
}

async function loadAll() {
  const [resCfg, resKeys] = await Promise.all([fetch('/internal/settings'), fetch('/internal/api-keys')]);
  currentCfg = await resCfg.json();
  keyStatus = await resKeys.json();

  const srv = currentCfg.server || {};
  $('srv_loopback').checked = srv.loopback_only !== false;

  const st = currentCfg.secure_tags || {};
  $('st_enabled').checked = st.enabled !== false;
  $('st_builtin').checked = st.enable_builtin_patterns !== false;
  $('st_badge').checked = st.show_replaced_badge !== false;
  $('st_tool_dec').checked = st.decrypt_in_tool_calls !== false;
  $('ui_enabled').checked = (currentCfg.secure_input_ui || {}).enabled !== false;

  const pii = currentCfg.local_pii_guard || {};
  $('pii_enabled').checked = pii.enabled !== false;
  $('pii_strict').value = pii.strict_level || 'balanced';
  $('pii_model').value = pii.model || '';
  $('pii_url').value = pii.base_url || '';

  const sb = currentCfg.session_buffer || {};
  $('sb_enabled').checked = sb.enabled !== false;
  $('sb_embed_enabled').checked = sb.embedding_enabled !== false;
  $('sb_resume_expired').checked = sb.resume_expired_hint !== false;
  $('sb_primary_embed').value = sb.primary_embed_model || 'models/gemini-embedding-2';
  $('sb_fallback_embed').value = sb.fallback_embed_model || 'models/gemini-embedding-001';
  $('sb_max_chars').value = sb.max_restore_chars || 3200;
  $('sb_recent_turns').value = sb.recent_turns || 6;
  $('sb_expire_hours').value = sb.expire_hours || 24;
  $('sb_fallback_idle').value = sb.fallback_idle_minutes || 30;

  const dr = currentCfg.decision_router || {};
  $('dr_enabled').checked = dr.enabled !== false;
  $('dr_fallback').checked = dr.fallback_to_default_on_error !== false;
  $('dr_inst').value = dr.routing_instructions || '';

  const criteriaMap = dr.backend_criteria || {};
  const backends = currentCfg.backends || {};
  backendRows = Object.entries(backends).map(([id, b]) => {
    const extra = Object.assign({}, b);
    delete extra.type; delete extra.model; delete extra.base_url; delete extra.api_key_env; delete extra.output_dir; delete extra.api_key; delete extra.fallback_models;
    const fbs = Array.isArray(b.fallback_models) ? b.fallback_models.join('\\n') : '';
    return {
      id,
      type: (b.type === 'openai_compatible' ? 'openai_compat' : (b.type || 'gemini_live')),
      model: b.model || '',
      fallback_models_text: fbs,
      base_url: b.base_url || '',
      api_key_env: b.api_key_env || '',
      output_dir: b.output_dir || '',
      criteria: criteriaMap[id] || '',
      extra,
    };
  });

  updateGoogleBadge();
  renderBackends();
  syncDefaultSelect(dr.default_backend || 'live');

  const tts = currentCfg.irodori_tts || {};
  $('tts_enabled').checked = !!tts.enabled;
  $('tts_quote').checked = tts.show_spoken_quote !== false;
  $('tts_voice').value = tts.voice || 'hermes';
  $('tts_url').value = tts.say_url || 'http://127.0.0.1:18081/say';
  setStatus('現在の設定を読み込みました。', true);
  refreshHealth();
}

$('btn_save').addEventListener('click', async () => {
  const newBackends = {};
  const newCriteria = {};
  for (const r of backendRows) {
    const id = (r.id || '').trim();
    if (!id) { setStatus('❌ バックエンド ID が空の行があります。', false); return; }
    if (Object.prototype.hasOwnProperty.call(newBackends, id)) {
      setStatus(`❌ バックエンド ID "${id}" が重複しています。`, false);
      return;
    }
    const obj = Object.assign({}, r.extra || {}, {
      type: r.type,
      model: (r.model || '').trim(),
    });
    if (r.type === 'gemini_live') {
      const fbs = String(r.fallback_models_text || '').split(/\\r?\\n/).map((s) => s.trim()).filter(Boolean);
      if (fbs.length) obj.fallback_models = fbs;
    } else if (r.type === 'openai_compat') {
      obj.base_url = (r.base_url || '').trim();
      if ((r.api_key_env || '').trim()) obj.api_key_env = r.api_key_env.trim();
    } else if (r.type === 'anthropic') {
      if ((r.base_url || '').trim()) obj.base_url = r.base_url.trim();
      if ((r.api_key_env || '').trim()) obj.api_key_env = r.api_key_env.trim();
    } else if (r.type === 'gemini_image') {
      if ((r.output_dir || '').trim()) obj.output_dir = r.output_dir.trim();
    }
    newBackends[id] = obj;
    if ((r.criteria || '').trim()) newCriteria[id] = r.criteria.trim();
  }

  const next = JSON.parse(JSON.stringify(currentCfg));
  next.server = Object.assign({}, next.server, {
    loopback_only: $('srv_loopback').checked,
  });
  next.secure_tags = Object.assign({}, next.secure_tags, {
    enabled: $('st_enabled').checked,
    enable_builtin_patterns: $('st_builtin').checked,
    show_replaced_badge: $('st_badge').checked,
    decrypt_in_tool_calls: $('st_tool_dec').checked,
  });
  next.secure_input_ui = Object.assign({}, next.secure_input_ui, {
    enabled: $('ui_enabled').checked,
  });
  next.local_pii_guard = Object.assign({}, next.local_pii_guard, {
    enabled: $('pii_enabled').checked,
    strict_level: $('pii_strict').value,
    model: $('pii_model').value.trim(),
    base_url: $('pii_url').value.trim(),
  });
  next.session_buffer = Object.assign({}, next.session_buffer, {
    enabled: $('sb_enabled').checked,
    embedding_enabled: $('sb_embed_enabled').checked,
    resume_expired_hint: $('sb_resume_expired').checked,
    primary_embed_model: $('sb_primary_embed').value.trim() || 'models/gemini-embedding-2',
    fallback_embed_model: $('sb_fallback_embed').value.trim() || 'models/gemini-embedding-001',
    max_restore_chars: Math.max(1200, Math.min(6000, Number($('sb_max_chars').value) || 3200)),
    recent_turns: Math.max(2, Math.min(16, Number($('sb_recent_turns').value) || 6)),
    expire_hours: Math.max(1, Math.min(168, Number($('sb_expire_hours').value) || 24)),
    fallback_idle_minutes: Math.max(5, Math.min(240, Number($('sb_fallback_idle').value) || 30)),
  });
  next.decision_router = Object.assign({}, next.decision_router, {
    enabled: $('dr_enabled').checked,
    fallback_to_default_on_error: $('dr_fallback').checked,
    default_backend: $('dr_default').value,
    routing_instructions: $('dr_inst').value.trim(),
    backend_criteria: newCriteria,
  });
  next.backends = newBackends;
  next.irodori_tts = Object.assign({}, next.irodori_tts, {
    enabled: $('tts_enabled').checked,
    show_spoken_quote: $('tts_quote').checked,
    voice: $('tts_voice').value.trim(),
    say_url: $('tts_url').value.trim(),
  });

  const res = await fetch('/internal/settings', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Router-Requested-With': '1' },
    body: JSON.stringify(next),
  });
  const data = await res.json();
  if (!res.ok) {
    setStatus('❌ ' + (data.detail || '保存に失敗しました'), false);
    return;
  }
  currentCfg = next;
  setStatus('✅ ' + data.message, true);
  refreshHealth();
});

$('btn_reload').addEventListener('click', loadAll);
$('btn_open_tag').addEventListener('click', async () => {
  window.open('/secure-input', '_blank');
});

loadAll();
</script>
</body>
</html>"""
        return HTMLResponse(page)

    return router
