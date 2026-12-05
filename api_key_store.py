"""
@title OS暗号化 API キー保管庫 (api_key_store.py)
@description router.json とは完全に分離した api_keys.json へ、crypto_store（Windows DPAPI /
             macOS Keychain / Linux Secret Service）で暗号化した API キーのみを保存する。
             UI 側へ返すのは「登録済みか否か」の状態のみで、復号済みキーや暗号文は一切返さない。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from crypto_store import current_scheme_name, decrypt_secret, encrypt_secret


def _read_store(store_path: Path) -> dict[str, Any]:
    if not store_path.is_file():
        return {"encryption": current_scheme_name(), "keys": {}}
    try:
        doc = json.loads(store_path.read_text(encoding="utf-8"))
        if isinstance(doc, dict) and isinstance(doc.get("keys"), dict):
            return doc
    except Exception:
        pass
    return {"encryption": current_scheme_name(), "keys": {}}


def _write_store(store_path: Path, doc: dict[str, Any]) -> None:
    store_path.parent.mkdir(parents=True, exist_ok=True)
    store_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        # POSIX 環境では所有者のみ読み書き可能 (0600) に制限する
        os.chmod(store_path, 0o600)
    except Exception:
        pass


def set_api_key(store_path: Path, key_id: str, raw_key: str) -> str:
    """
    @title API キーを暗号化して保存
    @description 指定 key_id の API キーを OS 暗号化して api_keys.json に保存する。
    @param store_path api_keys.json のパス
    @param key_id バックエンド名または "google"
    @param raw_key 平文 API キー（メモリ上のみで即暗号化）
    @returns 使用した暗号化方式名
    """
    kid = key_id.strip()
    secret = raw_key.strip()
    if not kid or not secret:
        raise ValueError("key_id と api_key は空にできません。")
    scheme, protected_b64 = encrypt_secret(secret)
    doc = _read_store(store_path)
    doc["encryption"] = current_scheme_name()
    keys = doc.setdefault("keys", {})
    keys[kid] = {
        "scheme": scheme,
        "protected_b64": protected_b64,
    }
    _write_store(store_path, doc)
    return scheme


def delete_api_key(store_path: Path, key_id: str) -> bool:
    """指定 key_id の暗号化 API キーを削除する。"""
    kid = key_id.strip()
    doc = _read_store(store_path)
    keys = doc.get("keys") or {}
    if kid not in keys:
        return False
    del keys[kid]
    _write_store(store_path, doc)
    return True


def get_api_key(store_path: Path, key_id: str) -> str:
    """指定 key_id の API キーをメモリ上で復号して返す（未登録・復号失敗時は空文字）。"""
    kid = key_id.strip()
    if not kid:
        return ""
    doc = _read_store(store_path)
    entry = (doc.get("keys") or {}).get(kid)
    if not isinstance(entry, dict):
        return ""
    scheme = str(entry.get("scheme") or "")
    b64 = str(entry.get("protected_b64") or "")
    if not scheme or not b64:
        return ""
    try:
        return decrypt_secret(b64, scheme).strip()
    except Exception:
        return ""


def list_key_status(store_path: Path) -> dict[str, dict[str, Any]]:
    """
    @title API キー登録状態の一覧取得（値・暗号文は一切返さない）
    @param store_path api_keys.json のパス
    @returns key_id -> {"stored": True, "scheme": "..."} の辞書
    """
    doc = _read_store(store_path)
    out: dict[str, dict[str, Any]] = {}
    for kid, entry in (doc.get("keys") or {}).items():
        if isinstance(entry, dict) and entry.get("protected_b64"):
            out[str(kid)] = {
                "stored": True,
                "scheme": str(entry.get("scheme") or "unknown"),
            }
    return out
