"""
@title Live AI Router 設定画面ランチャー (open_settings.py)
@description Windows / macOS / Linux 共通。ローカルの設定画面 (http://127.0.0.1:8086/settings) を既定ブラウザで開く。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import webbrowser


def main() -> int:
    parser = argparse.ArgumentParser(description="Live AI Router のローカル設定画面を開く")
    parser.add_argument(
        "--router-url",
        default=os.environ.get("SECURE_ROUTER_URL", "http://127.0.0.1:8086"),
        help="Live AI Router のベースURL",
    )
    parser.add_argument("--no-browser", action="store_true", help="ブラウザを起動せずURLのみ出力")
    args = parser.parse_args()

    url = f"{args.router_url.rstrip('/')}/settings"
    if not args.no_browser:
        webbrowser.open(url)
    print(json.dumps({"ok": True, "url": url, "message": "Live AI Router の設定画面をブラウザで開きました。"}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
