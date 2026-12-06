"""最後の画面が切断され、処理が落ち着いてからサーバーを止める。"""
from contextlib import contextmanager
from threading import Lock
from time import monotonic


class BrowserLifetime:
    def __init__(self, grace=6, clock=monotonic):
        self.grace = grace
        self.clock = clock
        self.lock = Lock()
        self.connections = 0
        self.last_disconnect = None
        self.stopping = False

    @contextmanager
    def connected(self):
        with self.lock:
            if self.stopping:
                raise RuntimeError("アプリは終了中です。")
            self.connections += 1
        try:
            yield
        finally:
            with self.lock:
                self.connections -= 1
                self.last_disconnect = self.clock()

    def ready(self, busy):
        with self.lock:
            if self.connections or self.last_disconnect is None:
                return False
            if self.clock() - self.last_disconnect < self.grace or busy():
                return False
            self.stopping = True
            return True
