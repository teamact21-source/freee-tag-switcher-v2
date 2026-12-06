"""ローカル保存。個人用ツールなので、認証情報も保存して毎回の入力を省く。

  - Client Secret / リフレッシュトークン → macOS キーチェーン（keyring）
  - Client ID・最後に使った事業所など   → data/settings.json（権限 600）
  - 実行履歴（undo 用の変更前後）        → data/history.sqlite3
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

import keyring

SERVICE = "freee-tag-switcher-v2"
DATA_DIR = Path(os.environ.get("FTS_DATA_DIR", Path(__file__).resolve().parent.parent / "data"))


def _ensure_dir() -> None:
    DATA_DIR.mkdir(mode=0o700, exist_ok=True)
    os.chmod(DATA_DIR, 0o700)  # 既にあるフォルダの権限も揃える


# ---------------- 設定 ----------------
_settings_lock = threading.RLock()


def load_settings() -> dict:
    p = DATA_DIR / "settings.json"
    with _settings_lock:
        if not p.exists():
            return {}
        try:
            s = json.loads(p.read_text("utf-8"))
            if isinstance(s, dict):
                return s
        except (ValueError, OSError):
            pass
        # 壊れた設定で起動できなくなるのを防ぐ。中身は捨てずに退避する
        p.replace(p.with_name(f"settings.broken-{int(time.time())}.json"))
        return {}


def save_settings(**kv) -> dict:
    with _settings_lock:  # 読む→書き換える→保存を1回ずつ（同時保存での上書き消失を防ぐ）
        _ensure_dir()
        s = load_settings()
        s.update(kv)
        p = DATA_DIR / "settings.json"
        fd, tmp = tempfile.mkstemp(dir=DATA_DIR, prefix=".settings-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(s, f, ensure_ascii=False, indent=2)
            os.chmod(tmp, 0o600)
            os.replace(tmp, p)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return s


# ---------------- 秘密情報 ----------------
def get_secret(name: str) -> str | None:
    return keyring.get_password(SERVICE, name)


def set_secret(name: str, value: str | None) -> None:
    if value:
        keyring.set_password(SERVICE, name, value)
    else:
        try:
            keyring.delete_password(SERVICE, name)
        except keyring.errors.PasswordDeleteError:
            pass


# ---------------- 実行履歴 ----------------
_lock = threading.Lock()


def _db() -> sqlite3.Connection:
    _ensure_dir()
    path = DATA_DIR / "history.sqlite3"
    path.touch(mode=0o600, exist_ok=True)
    os.chmod(path, 0o600)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript("""
    CREATE TABLE IF NOT EXISTS runs(
      id TEXT PRIMARY KEY, started_at REAL, company_id INTEGER, kind TEXT,
      dry_run INTEGER, spec TEXT, summary TEXT, undo_of TEXT);
    CREATE TABLE IF NOT EXISTS results(
      run_id TEXT, deal_id INTEGER, issue_date TEXT, status TEXT,
      changes TEXT, error TEXT, at REAL);
    CREATE INDEX IF NOT EXISTS results_run ON results(run_id);
    """)
    return con


def add_run(run_id: str, company_id: int, kind: str, dry_run: bool, spec: dict,
            undo_of: str | None = None) -> None:
    with _lock, _db() as con:
        con.execute("INSERT INTO runs VALUES(?,?,?,?,?,?,?,?)",
                    (run_id, time.time(), company_id, kind, int(dry_run),
                     json.dumps(spec, ensure_ascii=False), "", undo_of))


def set_summary(run_id: str, summary: dict) -> None:
    with _lock, _db() as con:
        con.execute("UPDATE runs SET summary=? WHERE id=?",
                    (json.dumps(summary, ensure_ascii=False), run_id))


def add_result(run_id: str, deal_id: int, issue_date: str, status: str,
               changes: list, error: str = "") -> None:
    """PENDING は PUT 前に書く（v1 と同じ。強制終了でも照合の起点が残る）。"""
    with _lock, _db() as con:
        con.execute("INSERT INTO results VALUES(?,?,?,?,?,?,?)",
                    (run_id, deal_id, issue_date, status,
                     json.dumps(changes, ensure_ascii=False), error, time.time()))


def list_runs(company_id: int, limit: int = 50) -> list[dict]:
    """選択中の事業所の履歴だけを返す（他の事業所の履歴は見せない）。"""
    with _lock, _db() as con:
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM runs WHERE company_id=? ORDER BY started_at DESC LIMIT ?",
            (company_id, limit))]
    for r in rows:
        r["spec"] = json.loads(r["spec"] or "{}")
        r["summary"] = json.loads(r["summary"] or "{}")
    return rows


def run_results(run_id: str) -> list[dict]:
    """取引ごとの最終状態（同じ取引の最後の行）を返す。"""
    with _lock, _db() as con:
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM results WHERE run_id=? ORDER BY rowid", (run_id,))]
    last: dict[int, dict] = {}
    for r in rows:
        r["changes"] = json.loads(r["changes"] or "[]")
        last[r["deal_id"]] = r
    return list(last.values())


def get_run(run_id: str) -> dict | None:
    with _lock, _db() as con:
        r = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if not r:
        return None
    r = dict(r)
    r["spec"] = json.loads(r["spec"] or "{}")
    r["summary"] = json.loads(r["summary"] or "{}")
    return r
