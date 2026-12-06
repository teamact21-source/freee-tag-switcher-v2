"""起動スクリプト:  .venv/bin/python run.py"""
import threading
import webbrowser

from freee_tag_switcher.app import HOST, OPEN_URL, PORT, app

if __name__ == "__main__":
    # 画面を開く鍵つき URL。タブを閉じたらこの URL を開き直す（起動ごとに変わる）
    threading.Timer(1.0, lambda: webbrowser.open(OPEN_URL)).start()
    print(f"🏷  freee Tag Switcher v2 → {OPEN_URL}  （終了は Ctrl+C）")
    app.run(host=HOST, port=PORT, debug=False, threaded=True)
