"""
@title クロスプラットフォーム セキュア入力画面ランチャー (open_secure_input.py)
@description Windows / macOS / Linux 共通。ローカルの Live AI Router (:8086) から
             使い捨てワンタイム URL を発行し、既定ブラウザでセキュア入力画面を開く。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
import webbrowser


def main() -> int:
    parser = argparse.ArgumentParser(description="ローカル専用セキュア入力画面を開く（Win/macOS/Linux共通）")
    parser.add_argument("--tag", default="<自宅の住所>", help="登録するセキュアタグ名")
    parser.add_argument("--type", choices=["address", "phone", "literal"], default="address", help="種別")
    parser.add_argument("--mask", action="store_true", help="初期状態で入力欄を伏せ字にする")
    parser.add_argument("--no-browser", action="store_true", help="ブラウザを起動せずURLのみ出力（テスト用）")
    parser.add_argument(
        "--router-url",
        default=os.environ.get("SECURE_ROUTER_URL", "http://127.0.0.1:8086"),
        help="Live AI Router のベースURL",
    )
    args = parser.parse_args()

    payload = json.dumps({"tag": args.tag, "type": args.type, "mask": args.mask}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{args.router_url.rstrip('/')}/internal/secure-input/session",
        data=payload,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    url = data["url"]
    if not args.no_browser:
        webbrowser.open(url)

    print(
        json.dumps(
            {
                "ok": True,
                "tag": args.tag,
                "type": args.type,
                "url": url if args.no_browser else "(opened in local browser)",
                "message": "ブラウザにローカル専用のセキュア入力画面を開きました（ワンタイムURL・AI非公開）。入力して登録ボタンを押してください。",
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
