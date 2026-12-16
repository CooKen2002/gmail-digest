"""SQLite state: watermark, processed IDs, runs, action plans, audit log."""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path

from .config import data_dir

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS processed (message_id TEXT PRIMARY KEY, run_id TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS runs (run_id TEXT PRIMARY KEY, started INTEGER, finished INTEGER,
  status TEXT, n_ok INTEGER, n_failed INTEGER, note TEXT);
CREATE TABLE IF NOT EXISTS plans (plan_id TEXT PRIMARY KEY, created INTEGER, payload TEXT, applied INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, source TEXT, detail TEXT);
"""


class State:
    def __init__(self, path: Path | None = None):
        self.db = sqlite3.connect(str(path or data_dir() / "state.db"))
        self.db.executescript(SCHEMA)

    # watermark -------------------------------------------------------------
    def get_watermark(self) -> int | None:
        r = self.db.execute("SELECT v FROM kv WHERE k='watermark'").fetchone()
        return int(r[0]) if r else None

    def set_watermark(self, ts: int) -> None:
        self.db.execute("INSERT OR REPLACE INTO kv VALUES ('watermark', ?)", (str(ts),))
        self.db.commit()

    # processed -------------------------------------------------------------
    def is_processed(self, mid: str) -> bool:
        return self.db.execute("SELECT 1 FROM processed WHERE message_id=?", (mid,)).fetchone() is not None

    def mark_processed(self, mids: list[str], run_id: str) -> None:
        now = int(time.time())
        self.db.executemany("INSERT OR IGNORE INTO processed VALUES (?,?,?)", [(m, run_id, now) for m in mids])
        self.db.commit()

    # runs ------------------------------------------------------------------
    def start_run(self) -> str:
        rid = uuid.uuid4().hex[:12]
        self.db.execute("INSERT INTO runs VALUES (?,?,NULL,'running',0,0,NULL)", (rid, int(time.time())))
        self.db.commit()
        return rid

    def finish_run(self, rid: str, status: str, ok: int, failed: int, note: str = "") -> None:
        self.db.execute("UPDATE runs SET finished=?, status=?, n_ok=?, n_failed=?, note=? WHERE run_id=?",
                        (int(time.time()), status, ok, failed, note, rid))
        self.db.commit()

    def last_runs(self, n: int = 5):
        return self.db.execute(
            "SELECT run_id, started, finished, status, n_ok, n_failed, note FROM runs ORDER BY started DESC LIMIT ?", (n,)
        ).fetchall()

    # plans -----------------------------------------------------------------
    def save_plan(self, payload: dict) -> str:
        pid = uuid.uuid4().hex[:10]
        self.db.execute("INSERT INTO plans (plan_id, created, payload) VALUES (?,?,?)",
                        (pid, int(time.time()), json.dumps(payload)))
        self.db.commit()
        return pid

    def get_plan(self, pid: str):
        r = self.db.execute("SELECT created, payload, applied FROM plans WHERE plan_id=?", (pid,)).fetchone()
        return None if not r else {"created": r[0], "payload": json.loads(r[1]), "applied": bool(r[2])}

    def mark_plan_applied(self, pid: str) -> None:
        self.db.execute("UPDATE plans SET applied=1 WHERE plan_id=?", (pid,))
        self.db.commit()

    def audit(self, source: str, detail: dict) -> None:
        self.db.execute("INSERT INTO audit (ts, source, detail) VALUES (?,?,?)",
                        (int(time.time()), source, json.dumps(detail)))
        self.db.commit()
