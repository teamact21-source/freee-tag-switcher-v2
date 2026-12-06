"""ローカル保存。個人用ツールなので、認証情報も保存して毎回の入力を省く。

  - Client Secret / リフレッシュトークン → macOS キーチェーン（keyring）
  - Client ID・最後に使った事業所など   → data/settings.json（権限 600）
  - 実行履歴（undo 用の変更前後）        → data/history.sqlite3
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

import keyring

SERVICE = "freee-tag-switcher-v2"
DATA_DIR = Path(os.environ.get("FTS_DATA_DIR", Path(__file__).resolve().parent.parent / "data"))


def _ensure_dir() -> None:
    DATA_DIR.mkdir(mode=0o700, exist_ok=True)


# ---------------- 設定 ----------------
def load_settings() -> dict:
    p = DATA_DIR / "settings.json"
    if not p.exists():
        return {}
    return json.loads(p.read_text("utf-8"))


def save_settings(**kv) -> dict:
    _ensure_dir()
    s = load_settings()
    s.update(kv)
    p = DATA_DIR / "settings.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, ensure_ascii=False, indent=2), "utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(p)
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
    con = sqlite3.connect(DATA_DIR / "history.sqlite3")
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


def list_runs(company_id: int | None = None, limit: int = 50) -> list[dict]:
    with _lock, _db() as con:
        q = "SELECT * FROM runs" + (" WHERE company_id=?" if company_id else "") + \
            " ORDER BY started_at DESC LIMIT ?"
        args = (company_id, limit) if company_id else (limit,)
        rows = [dict(r) for r in con.execute(q, args)]
    for r in rows:
        r["spec"] = json.loads(r["spec"] or "{}")
        r["summary"] = json.loads(r["summary"] or "{}")
    return rows


def run_results(run_id: str) -> list[dict]:
    """取引ごとの最終状態（同じ取引の最後の行）を返す。"""
    with _lock, _db() as con:
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM results WHERE run_id=? ORDER BY at", (run_id,))]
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
