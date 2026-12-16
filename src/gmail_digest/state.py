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

-- v2: classified emails (no bodies; fields + permalink only). Source of truth for digests/Sheet/MCP.
CREATE TABLE IF NOT EXISTS messages (
  message_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, internal_ts INTEGER NOT NULL,
  sender TEXT, subject TEXT, category TEXT NOT NULL, urgency TEXT NOT NULL,
  tags TEXT NOT NULL DEFAULT '[]', summary TEXT, fields TEXT NOT NULL DEFAULT '{}',
  permalink TEXT, run_id TEXT, model TEXT, rules TEXT NOT NULL DEFAULT '[]', classified_at INTEGER);
CREATE INDEX IF NOT EXISTS idx_messages_thread ON messages(thread_id, internal_ts);
CREATE INDEX IF NOT EXISTS idx_messages_ts ON messages(internal_ts);

-- v2: every applied Gmail change, with before/after labels, so a run can be undone.
CREATE TABLE IF NOT EXISTS mutations (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, message_id TEXT NOT NULL,
  labels_before TEXT NOT NULL, labels_after TEXT NOT NULL, applied_at INTEGER, undone_at INTEGER);
CREATE INDEX IF NOT EXISTS idx_mutations_run ON mutations(run_id);

-- v2: Telegram messages to (re)send; best-effort, never blocks mailbox changes.
CREATE TABLE IF NOT EXISTS telegram_outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, kind TEXT NOT NULL, text TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
  created INTEGER, sent_at INTEGER, error TEXT);
"""

SCHEMA_VERSION = 2
# columns added to existing tables in v2: (table, column, ddl)
_ADDED_COLUMNS = [
    ("runs", "mode", "TEXT"),
    ("runs", "after_ts", "INTEGER"),
    ("runs", "before_ts", "INTEGER"),
    ("runs", "n_applied", "INTEGER DEFAULT 0"),
]


class State:
    def __init__(self, path: Path | None = None):
        self.db = sqlite3.connect(str(path or data_dir() / "state.db"))
        self.db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Idempotent upgrade of a v1 database in place (keeps watermark, processed IDs, runs)."""
        for table, col, ddl in _ADDED_COLUMNS:
            cols = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
        self.db.execute("INSERT OR REPLACE INTO kv VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
        self.db.commit()

    # messages (classified results) ------------------------------------------
    def upsert_message(self, m: dict) -> None:
        """m keys: message_id, thread_id, internal_ts, sender, subject, category, urgency, tags(list),
        summary, fields(dict), permalink, run_id, model, rules(list)."""
        self.db.execute(
            """INSERT INTO messages (message_id, thread_id, internal_ts, sender, subject, category, urgency,
                 tags, summary, fields, permalink, run_id, model, rules, classified_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(message_id) DO UPDATE SET category=excluded.category, urgency=excluded.urgency,
                 tags=excluded.tags, summary=excluded.summary, fields=excluded.fields, run_id=excluded.run_id,
                 model=excluded.model, rules=excluded.rules, classified_at=excluded.classified_at""",
            (m["message_id"], m["thread_id"], m["internal_ts"], m.get("sender"), m.get("subject"),
             m["category"], m["urgency"], json.dumps(m.get("tags", [])), m.get("summary"),
             json.dumps(m.get("fields", {}), ensure_ascii=False), m.get("permalink"), m.get("run_id"),
             m.get("model"), json.dumps(m.get("rules", [])), int(time.time())))
        self.db.commit()

    def _msg_rows(self, where: str, args: tuple) -> list[dict]:
        cur = self.db.execute(f"SELECT * FROM messages {where}", args)
        names = [d[0] for d in cur.description]
        out = []
        for row in cur.fetchall():
            d = dict(zip(names, row))
            d["tags"], d["fields"], d["rules"] = json.loads(d["tags"]), json.loads(d["fields"]), json.loads(d["rules"])
            out.append(d)
        return out

    def get_message(self, mid: str) -> dict | None:
        r = self._msg_rows("WHERE message_id=?", (mid,))
        return r[0] if r else None

    def messages_since(self, ts: int) -> list[dict]:
        return self._msg_rows("WHERE internal_ts>=? ORDER BY internal_ts DESC", (ts,))

    def search_messages(self, text: str = "", category: str = "", urgency: str = "", tag: str = "",
                        since_ts: int = 0, limit: int = 20) -> list[dict]:
        """Filter stored rows. `text` matches subject/sender/summary (LIKE wildcards escaped)."""
        where, args = ["internal_ts>=?"], [since_ts]
        if text:
            esc = text.replace("!", "!!").replace("%", "!%").replace("_", "!_")
            where.append("(subject LIKE ? ESCAPE '!' OR sender LIKE ? ESCAPE '!' OR summary LIKE ? ESCAPE '!')")
            args += [f"%{esc}%"] * 3
        if category:
            where.append("category=?"); args.append(category)
        if urgency:
            where.append("urgency=?"); args.append(urgency)
        if tag:
            where.append("tags LIKE ?"); args.append(f'%{json.dumps(tag)}%')
        return self._msg_rows("WHERE " + " AND ".join(where) + " ORDER BY internal_ts DESC LIMIT ?",
                              (*args, max(1, min(limit, 100))))

    def thread_messages(self, thread_id: str) -> list[dict]:
        return self._msg_rows("WHERE thread_id=? ORDER BY internal_ts", (thread_id,))

    def messages_for_run(self, run_id: str) -> list[dict]:
        return self._msg_rows("WHERE run_id=? ORDER BY internal_ts DESC", (run_id,))

    # mutations (for undo) ---------------------------------------------------
    def record_mutation(self, run_id: str, message_id: str, before: list[str], after: list[str]) -> None:
        self.db.execute("INSERT INTO mutations (run_id, message_id, labels_before, labels_after, applied_at) "
                        "VALUES (?,?,?,?,?)", (run_id, message_id, json.dumps(before), json.dumps(after), int(time.time())))
        self.db.commit()

    def active_mutations(self, run_id: str) -> list[dict]:
        rows = self.db.execute("SELECT id, message_id, labels_before, labels_after FROM mutations "
                               "WHERE run_id=? AND undone_at IS NULL ORDER BY id", (run_id,)).fetchall()
        return [{"id": i, "message_id": m, "before": json.loads(b), "after": json.loads(a)} for i, m, b, a in rows]

    def mark_undone(self, ids: list[int]) -> None:
        now = int(time.time())
        self.db.executemany("UPDATE mutations SET undone_at=? WHERE id=?", [(now, i) for i in ids])
        self.db.commit()

    # telegram outbox --------------------------------------------------------
    def enqueue_telegram(self, run_id: str | None, kind: str, text: str) -> int:
        cur = self.db.execute("INSERT INTO telegram_outbox (run_id, kind, text, created) VALUES (?,?,?,?)",
                              (run_id, kind, text, int(time.time())))
        self.db.commit()
        return cur.lastrowid

    def pending_telegram(self, max_attempts: int = 5) -> list[dict]:
        rows = self.db.execute("SELECT id, run_id, kind, text, attempts FROM telegram_outbox "
                               "WHERE status='pending' AND attempts<? ORDER BY id", (max_attempts,)).fetchall()
        return [{"id": i, "run_id": r, "kind": k, "text": t, "attempts": a} for i, r, k, t, a in rows]

    def expire_telegram(self, max_age_seconds: int) -> None:
        """Drop undelivered messages that are too old to be useful."""
        self.db.execute("UPDATE telegram_outbox SET status='expired' WHERE status='pending' AND created<?",
                        (int(time.time()) - max_age_seconds,))
        self.db.commit()

    def mark_telegram(self, mid: int, ok: bool, error: str = "") -> None:
        if ok:
            self.db.execute("UPDATE telegram_outbox SET status='sent', sent_at=?, attempts=attempts+1, error=NULL "
                            "WHERE id=?", (int(time.time()), mid))
        else:
            self.db.execute("UPDATE telegram_outbox SET attempts=attempts+1, error=? WHERE id=?", (error[:300], mid))
        self.db.commit()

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
        self.db.execute("INSERT INTO runs (run_id, started, status, n_ok, n_failed) VALUES (?,?,'running',0,0)",
                        (rid, int(time.time())))
        self.db.commit()
        return rid

    def finish_run(self, rid: str, status: str, ok: int, failed: int, note: str = "", applied: int = 0) -> None:
        self.db.execute("UPDATE runs SET finished=?, status=?, n_ok=?, n_failed=?, note=?, n_applied=? WHERE run_id=?",
                        (int(time.time()), status, ok, failed, note, applied, rid))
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
