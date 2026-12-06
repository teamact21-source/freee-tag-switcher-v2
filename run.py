"""起動スクリプト: .venv/bin/python run.py"""
import threading
import webbrowser

from werkzeug.serving import make_server

from freee_tag_switcher.app import HOST, OPEN_URL, PORT, app, client, jobs, lifetime


def serve(server):
    server.timeout = 0.5
    while not lifetime.ready(lambda: jobs.is_running() or client.awaiting_callback()):
        server.handle_request()


if __name__ == "__main__":
    with make_server(HOST, PORT, app, threaded=True) as server:
        print(f"🏷  freee Tag Switcher v2 → {OPEN_URL} （最後のタブを閉じると終了）", flush=True)
        threading.Thread(target=webbrowser.open, args=(OPEN_URL,), daemon=True).start()
        try:
            serve(server)
        except KeyboardInterrupt:
            pass
