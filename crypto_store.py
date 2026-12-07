"""
@title クロスプラットフォーム暗号化ストレージ (crypto_store.py)
@description Windows / macOS / Linux の各 OS で平文や鍵ファイルをディスクに残さず
             tags.json の機密値を暗号化・復号する共通モジュール。
             - Windows: ネイティブ DPAPI (CurrentUser / crypt32)
             - macOS:   macOS Keychain (security CLI) + Fernet (AES-128-CBC + HMAC)
             - Linux:   Secret Service (secret-tool / keyring) または
                        環境変数 SECURE_ROUTER_PASSPHRASE (PBKDF2 -> RAM鍵のみ) + Fernet
"""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import platform
import secrets
import shutil
import subprocess
import tempfile
from typing import Any, Tuple

_SYSTEM = platform.system().lower()
_KEYRING_SERVICE = "secure-ai-router"
_KEYRING_ACCOUNT = "tags-master-key"
# PBKDF2 反復回数（ヘッドレス Linux でパスフレーズから鍵導出する際の強度設定）
_PBKDF2_ITERATIONS = 390_000
_PBKDF2_SALT = b"secure-ai-router-tags-v1"


# --- Windows DPAPI (CurrentUser) ---
if _SYSTEM == "windows":
    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _crypt32 = ctypes.windll.crypt32
    _kernel32 = ctypes.windll.kernel32
    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt32.CryptProtectData.restype = wintypes.BOOL
    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    _kernel32.LocalFree.restype = wintypes.HLOCAL


def _win_dpapi_protect(plain_bytes: bytes) -> bytes:
    buf = ctypes.create_string_buffer(plain_bytes, len(plain_bytes))
    in_blob = _DATA_BLOB(len(plain_bytes), buf)
    out_blob = _DATA_BLOB()
    ok = _crypt32.CryptProtectData(
        ctypes.byref(in_blob), "secure-ai-router", None, None, None, 0, ctypes.byref(out_blob)
    )
    if not ok:
        raise RuntimeError("Windows DPAPI CryptProtectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            _kernel32.LocalFree(out_blob.pbData)


def _win_dpapi_unprotect(enc_bytes: bytes) -> bytes:
    buf = ctypes.create_string_buffer(enc_bytes, len(enc_bytes))
    in_blob = _DATA_BLOB(len(enc_bytes), buf)
    out_blob = _DATA_BLOB()
    ok = _crypt32.CryptUnprotectData(
        ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)
    )
    if not ok:
        raise RuntimeError("Windows DPAPI CryptUnprotectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            _kernel32.LocalFree(out_blob.pbData)


def atomic_write_json(path: Path, data: Any, restrict_mode: bool = False) -> None:
    """一時ファイルへ書き出し fsync 後に os.replace で原子的置換する（途中クラッシュによる破損防止）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if restrict_mode:
            try:
                os.chmod(tmp_name, 0o600)
            except Exception:
                pass
        os.replace(tmp_name, str(path))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except Exception:
            pass
        raise


# --- macOS Keychain / Linux Secret Service / Headless Passphrase -> Fernet ---
def _derive_fernet_key_from_passphrase(passphrase: str) -> bytes:
    dk = hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), _PBKDF2_SALT, _PBKDF2_ITERATIONS, dklen=32)
    return base64.urlsafe_b64encode(dk)


def _get_or_create_unix_fernet_key() -> bytes:
    # 1. ヘッドレス Linux / コンテナ向け: 環境変数パスフレーズ（鍵は RAM 上のみ）
    passphrase = os.environ.get("SECURE_ROUTER_PASSPHRASE", "").strip()
    if passphrase:
        return _derive_fernet_key_from_passphrase(passphrase)

    # 2. macOS Keychain
    if _SYSTEM == "darwin" and shutil.which("security"):
        r = subprocess.run(
            ["security", "find-generic-password", "-s", _KEYRING_SERVICE, "-a", _KEYRING_ACCOUNT, "-w"],
            capture_output=True, text=True, check=False,
        )
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip().encode("ascii")
        new_key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
        subprocess.run(
            ["security", "add-generic-password", "-U", "-s", _KEYRING_SERVICE, "-a", _KEYRING_ACCOUNT, "-w", new_key],
            check=True, capture_output=True, text=True,
        )
        return new_key.encode("ascii")

    # 3. Linux Secret Service (secret-tool: GNOME Keyring / KWallet)
    if _SYSTEM == "linux" and shutil.which("secret-tool"):
        r = subprocess.run(
            ["secret-tool", "lookup", "service", _KEYRING_SERVICE, "account", _KEYRING_ACCOUNT],
            capture_output=True, text=True, check=False,
        )
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip().encode("ascii")
        new_key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
        subprocess.run(
            ["secret-tool", "store", "--label=Secure AI Router Master Key", "service", _KEYRING_SERVICE, "account", _KEYRING_ACCOUNT],
            input=new_key, check=True, capture_output=True, text=True,
        )
        return new_key.encode("ascii")

    # 4. Python keyring パッケージが入っていれば利用
    try:
        import keyring  # type: ignore

        existing = keyring.get_password(_KEYRING_SERVICE, _KEYRING_ACCOUNT)
        if existing:
            return existing.encode("ascii")
        new_key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
        keyring.set_password(_KEYRING_SERVICE, _KEYRING_ACCOUNT, new_key)
        return new_key.encode("ascii")
    except Exception:
        pass

    raise RuntimeError(
        "OS キーチェーンが利用できません。Linux ヘッドレス環境では環境変数 "
        "SECURE_ROUTER_PASSPHRASE を設定するか secret-tool (libsecret) を導入してください。"
    )


def current_scheme_name() -> str:
    """現在の OS で使用する暗号化スキーム名を返す。"""
    if _SYSTEM == "windows":
        return "windows-dpapi"
    return "fernet-v1"


def encrypt_secret(plain_text: str) -> Tuple[str, str]:
    """
    @title 機密文字列の暗号化（クロスプラットフォーム）
    @description Windows では DPAPI、macOS/Linux では OS キーチェーン鍵＋Fernet で暗号化する。
    @param plain_text 平文の機密文字列
    @returns (scheme, protected_b64) のタプル
    """
    raw = plain_text.encode("utf-8")
    if _SYSTEM == "windows":
        enc = _win_dpapi_protect(raw)
        return "windows-dpapi", base64.b64encode(enc).decode("ascii")

    from cryptography.fernet import Fernet

    key = _get_or_create_unix_fernet_key()
    token = Fernet(key).encrypt(raw)
    return "fernet-v1", token.decode("ascii")


def decrypt_secret(protected_b64: str, scheme: str = "") -> str:
    """
    @title 機密文字列の復号（メモリ上のみ）
    @description scheme に応じて DPAPI または Fernet で復号する。失敗時は空文字を返す。
    @param protected_b64 暗号化済み文字列
    @param scheme 暗号化スキーム名 ("windows-dpapi" / "fernet-v1" / 空なら OS 既定)
    @returns 復号された平文文字列
    """
    if not protected_b64:
        return ""
    use_scheme = (scheme or current_scheme_name()).strip().lower()
    try:
        if use_scheme in ("windows-dpapi", "windows-dpapi-current-user") and _SYSTEM == "windows":
            enc = base64.b64decode(protected_b64)
            return _win_dpapi_unprotect(enc).decode("utf-8", errors="replace")
        if use_scheme == "fernet-v1":
            from cryptography.fernet import Fernet

            key = _get_or_create_unix_fernet_key()
            return Fernet(key).decrypt(protected_b64.encode("ascii")).decode("utf-8", errors="replace")
    except Exception:
        return ""
    return ""
