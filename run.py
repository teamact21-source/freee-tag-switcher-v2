"""起動スクリプト:  .venv/bin/python run.py"""
import threading
import webbrowser

from freee_tag_switcher.app import HOST, PORT, app

if __name__ == "__main__":
    threading.Timer(1.0, lambda: webbrowser.open(f"http://{HOST}:{PORT}/")).start()
    print(f"🏷  freee Tag Switcher v2 → http://{HOST}:{PORT}/  （終了は Ctrl+C）")
    app.run(host=HOST, port=PORT, debug=False, threaded=True)
