"""
@title Hermes Agent 用カスタムエンドポイント自動登録スクリプト (register-hermes.py)
@description Hermes の config.yaml を自動検出し、タイムスタンプ付きバックアップを作成した上で
             providers: 配下に live-ai-router (http://127.0.0.1:8086/v1) を非破壊で追加する。
             既存のエンドポイントやコメントは一切壊さず、既に登録済みなら何もしない。
"""

from __future__ import annotations

import argparse
from datetime import datetime
import os
from pathlib import Path
import re
import shutil
import sys


def _find_hermes_config(explicit: str = "") -> Path | None:
    if explicit:
        p = Path(explicit)
        return p if p.is_file() else None
    base_dir = Path(__file__).resolve().parent
    candidates = [
        base_dir.parent / "config.yaml",
        Path(os.environ["HERMES_HOME"]) / "config.yaml" if os.environ.get("HERMES_HOME") else None,
        Path.home() / ".hermes" / "config.yaml",
    ]
    for c in candidates:
        if c is not None and c.is_file():
            return c
    return None


def _insert_provider_entry(text: str, name: str, base_url: str, api_key: str) -> tuple[str, bool]:
    """providers: セクションへ非破壊でエントリを差し込む。(新テキスト, 変更ありか) を返す。"""
    if re.search(rf"(?m)^[ \t]+{re.escape(name)}\s*:", text):
        return text, False

    entry_lines = [
        f"  {name}:",
        f'    base_url: "{base_url}"',
        f'    api_key: "{api_key}"',
    ]
    newline = "\r\n" if "\r\n" in text else "\n"
    block = newline.join(entry_lines)

    m = re.search(r"(?m)^providers\s*:\s*(?:#.*)?$", text)
    if m:
        pos = m.end()
        return text[:pos] + newline + block + text[pos:], True

    sep = "" if text.endswith(("\n", "\r\n")) else newline
    return text + sep + newline + "providers:" + newline + block + newline, True


def main() -> int:
    parser = argparse.ArgumentParser(description="Hermes config.yaml へ live-ai-router を安全に追加する")
    parser.add_argument("--config", default="", help="Hermes の config.yaml パス（省略時は自動検出）")
    parser.add_argument("--name", default="live-ai-router", help="登録するプロバイダー ID")
    parser.add_argument("--port", type=int, default=8086, help="Live AI Router のポート番号")
    parser.add_argument("--dry-run", action="store_true", help="書き込まずに検出結果のみ表示")
    parser.add_argument(
        "--install-irodori-plugin",
        action="store_true",
        help="同梱の plugins/irodori-notify を Hermes の plugins/ へコピー導入する",
    )
    args = parser.parse_args()

    cfg_path = _find_hermes_config(args.config)
    if cfg_path is None:
        print("[エラー] Hermes の config.yaml が見つかりませんでした。--config でパスを指定してください。", file=sys.stderr)
        return 1

    raw = cfg_path.read_text(encoding="utf-8")
    base_url = f"http://127.0.0.1:{args.port}/v1"
    updated, changed = _insert_provider_entry(raw, args.name, base_url, "local-not-needed")

    if not changed:
        print(f"[完了] '{args.name}' は既に {cfg_path} に登録済みです。")
    elif args.dry_run:
        print(f"[dry-run] {cfg_path} へ '{args.name}' ({base_url}) を追加可能です。")
    else:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        bak_path = cfg_path.with_name(f"{cfg_path.name}.bak.{stamp}")
        shutil.copy2(cfg_path, bak_path)
        cfg_path.write_text(updated, encoding="utf-8")
        print(f"[成功] {cfg_path} に '{args.name}' ({base_url}) を追加しました！")
        print(f"       バックアップ: {bak_path}")
        print("       Hermes Desktop の「設定 → プロバイダー → カスタムエンドポイント」から Use を押して切り替えてください。")

    if args.install_irodori_plugin:
        src_plugin = Path(__file__).resolve().parent / "plugins" / "irodori-notify"
        dst_plugin = cfg_path.parent / "plugins" / "irodori-notify"
        if not src_plugin.is_dir():
            print(f"[エラー] 同梱プラグインが見つかりません: {src_plugin}", file=sys.stderr)
            return 1
        if args.dry_run:
            print(f"[dry-run] {src_plugin} -> {dst_plugin} へ導入可能です。")
            return 0
        dst_plugin.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src_plugin, dst_plugin, dirs_exist_ok=True)
        print(f"[成功] irodori-notify プラグインを {dst_plugin} へ導入しました（Hermes 再起動で有効化）。")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
