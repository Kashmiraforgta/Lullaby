"""SQLite store: incidents, an append-only audit trail, alert idempotency, and the work queue.

SQLite keeps the MVP to zero extra services. Swap for Postgres + Redis later without
changing callers: everything goes through this class.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

OPEN, INVESTIGATING, DIAGNOSED = "open", "investigating", "diagnosed"
AWAITING, REMEDIATING = "awaiting_approval", "remediating"
RESOLVED, FAILED, REJECTED = "resolved", "failed", "rejected"
# While an incident is in one of these states, new alerts for the same service+alertname are folded into it.
ACTIVE = (OPEN, INVESTIGATING, DIAGNOSED, AWAITING, REMEDIATING)

SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  fingerprint TEXT NOT NULL,
  service TEXT NOT NULL,
  alertname TEXT NOT NULL,
  severity TEXT NOT NULL DEFAULT 'warning',
  summary TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'open',
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at REAL NOT NULL DEFAULT 0,
  claimed_at REAL,
  diagnosis TEXT,
  proposed_action TEXT,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_incidents_fp ON incidents(fingerprint, status);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  incident_id INTEGER NOT NULL REFERENCES incidents(id),
  ts REAL NOT NULL,
  kind TEXT NOT NULL,
  data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_inc ON events(incident_id);
CREATE TABLE IF NOT EXISTS seen_alerts (
  alert_id TEXT PRIMARY KEY,
  incident_id INTEGER NOT NULL,
  ts REAL NOT NULL
);
"""

_IN_ACTIVE = ",".join("?" * len(ACTIVE))


def fingerprint(service: str, alertname: str) -> str:
    return hashlib.sha256(f"{service}|{alertname}".encode()).hexdigest()[:16]


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9_]{3,}", text.lower()))


def _incident(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    for key in ("diagnosis", "proposed_action"):
        if d.get(key):
            d[key] = json.loads(d[key])
    return d


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        conn = sqlite3.connect(self.path, timeout=30)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
        finally:
            conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """One write transaction. BEGIN IMMEDIATE takes the write lock up front, so two
        workers can never both read-then-write the same row."""
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def _read(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    @staticmethod
    def _event(conn: sqlite3.Connection, incident_id: int, kind: str, data: Any, now: float) -> None:
        conn.execute(
            "INSERT INTO events(incident_id, ts, kind, data) VALUES (?,?,?,?)",
            (incident_id, now, kind, json.dumps(data, default=str)),
        )

    # --- ingestion -------------------------------------------------------------------------------

    def ingest_alert(self, alert: dict, now: float | None = None) -> tuple[int, bool]:
        """Returns (incident_id, created). Safe to call twice with the same alert."""
        now = now if now is not None else time.time()
        fp = fingerprint(alert["service"], alert["alertname"])
        alert_id = alert.get("alert_id") or hashlib.sha256(
            json.dumps(alert, sort_keys=True, default=str).encode()
        ).hexdigest()[:32]
        with self._tx() as c:
            seen = c.execute("SELECT incident_id FROM seen_alerts WHERE alert_id=?", (alert_id,)).fetchone()
            if seen:
                return seen["incident_id"], False
            active = c.execute(
                f"SELECT id FROM incidents WHERE fingerprint=? AND status IN ({_IN_ACTIVE}) ORDER BY id DESC LIMIT 1",
                (fp, *ACTIVE),
            ).fetchone()
            if active:
                incident_id, created = active["id"], False
                self._event(c, incident_id, "alert_deduped", {"alert_id": alert_id, "summary": alert.get("summary")}, now)
                c.execute("UPDATE incidents SET updated_at=? WHERE id=?", (now, incident_id))
            else:
                cur = c.execute(
                    "INSERT INTO incidents(fingerprint, service, alertname, severity, summary, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (fp, alert["service"], alert["alertname"], alert.get("severity", "warning"),
                     alert.get("summary", ""), now, now),
                )
                incident_id, created = cur.lastrowid, True
                self._event(c, incident_id, "alert_received", alert, now)
            c.execute("INSERT INTO seen_alerts(alert_id, incident_id, ts) VALUES (?,?,?)", (alert_id, incident_id, now))
            return incident_id, created

    # --- queue -----------------------------------------------------------------------------------

    def claim_next(self, now: float | None = None) -> dict | None:
        """Atomically claim the most urgent open incident that is due. Two workers never get the same one."""
        now = now if now is not None else time.time()
        with self._tx() as c:
            row = c.execute(
                "SELECT id FROM incidents WHERE status=? AND next_attempt_at<=?"
                " ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END, id LIMIT 1",
                (OPEN, now),
            ).fetchone()
            if row is None:
                return None
            c.execute(
                "UPDATE incidents SET status=?, claimed_at=?, attempts=attempts+1, updated_at=? WHERE id=?",
                (INVESTIGATING, now, now, row["id"]),
            )
            claimed = c.execute("SELECT * FROM incidents WHERE id=?", (row["id"],)).fetchone()
            self._event(c, row["id"], "investigation_started", {"attempt": claimed["attempts"]}, now)
            return _incident(claimed)

    def record_failure(self, incident_id: int, error: str, max_attempts: int,
                       now: float | None = None, backoff_base: float = 5.0) -> str:
        """An investigation attempt crashed. Retry with backoff, or escalate after max_attempts."""
        now = now if now is not None else time.time()
        with self._tx() as c:
            row = c.execute("SELECT attempts FROM incidents WHERE id=?", (incident_id,)).fetchone()
            attempts = row["attempts"]
            if attempts >= max_attempts:
                c.execute("UPDATE incidents SET status=?, updated_at=? WHERE id=?", (FAILED, now, incident_id))
                self._event(c, incident_id, "escalated_to_human", {"reason": error, "attempts": attempts}, now)
                return FAILED
            delay = backoff_base * 2 ** (attempts - 1)
            c.execute(
                "UPDATE incidents SET status=?, next_attempt_at=?, claimed_at=NULL, updated_at=? WHERE id=?",
                (OPEN, now + delay, now, incident_id),
            )
            self._event(c, incident_id, "investigation_failed", {"error": error, "retry_in_s": delay}, now)
            return OPEN

    def requeue_stale(self, stale_seconds: float, max_attempts: int, now: float | None = None) -> int:
        """Recover incidents whose worker died mid-investigation."""
        now = now if now is not None else time.time()
        count = 0
        with self._tx() as c:
            rows = c.execute(
                "SELECT id, attempts FROM incidents WHERE status=? AND claimed_at < ?",
                (INVESTIGATING, now - stale_seconds),
            ).fetchall()
            for row in rows:
                if row["attempts"] >= max_attempts:
                    c.execute("UPDATE incidents SET status=?, updated_at=? WHERE id=?", (FAILED, now, row["id"]))
                    self._event(c, row["id"], "escalated_to_human", {"reason": "worker died repeatedly"}, now)
                else:
                    c.execute(
                        "UPDATE incidents SET status=?, claimed_at=NULL, updated_at=? WHERE id=?",
                        (OPEN, now, row["id"]),
                    )
                    self._event(c, row["id"], "requeued_stale", {}, now)
                count += 1
        return count

    # --- state changes ---------------------------------------------------------------------------

    def add_event(self, incident_id: int, kind: str, data: Any, now: float | None = None) -> None:
        with self._tx() as c:
            self._event(c, incident_id, kind, data, now if now is not None else time.time())

    def transition(self, incident_id: int, from_status: str, to_status: str,
                   kind: str | None = None, data: Any = None, now: float | None = None) -> bool:
        """Compare-and-set a status. Returns False if the incident was not in `from_status`."""
        now = now if now is not None else time.time()
        with self._tx() as c:
            cur = c.execute(
                "UPDATE incidents SET status=?, updated_at=? WHERE id=? AND status=?",
                (to_status, now, incident_id, from_status),
            )
            if cur.rowcount == 0:
                return False
            if kind:
                self._event(c, incident_id, kind, data or {}, now)
            return True

    def set_diagnosis(self, incident_id: int, diagnosis: dict, action: dict | None, now: float | None = None) -> bool:
        now = now if now is not None else time.time()
        status = AWAITING if action else DIAGNOSED
        with self._tx() as c:
            cur = c.execute(
                "UPDATE incidents SET diagnosis=?, proposed_action=?, status=?, updated_at=? WHERE id=? AND status=?",
                (json.dumps(diagnosis), json.dumps(action) if action else None, status, now, incident_id, INVESTIGATING),
            )
            if cur.rowcount == 0:
                return False
            self._event(c, incident_id, "diagnosis", {"diagnosis": diagnosis, "proposed_action": action}, now)
            return True

    # --- reads -----------------------------------------------------------------------------------

    def get_incident(self, incident_id: int) -> dict | None:
        rows = self._read("SELECT * FROM incidents WHERE id=?", (incident_id,))
        return _incident(rows[0]) if rows else None

    def events(self, incident_id: int) -> list[dict]:
        rows = self._read("SELECT ts, kind, data FROM events WHERE incident_id=? ORDER BY id", (incident_id,))
        return [{"ts": r["ts"], "kind": r["kind"], "data": json.loads(r["data"])} for r in rows]

    def list_incidents(self, limit: int = 50) -> list[dict]:
        rows = self._read("SELECT * FROM incidents ORDER BY id DESC LIMIT ?", (limit,))
        return [_incident(r) for r in rows]

    def search_similar(self, query: str, limit: int = 3) -> list[dict]:
        """Keyword-overlap search over resolved incidents. Replace with embeddings (pgvector) later."""
        q = _tokens(query)
        scored = []
        for r in self._read("SELECT * FROM incidents WHERE status=? AND diagnosis IS NOT NULL", (RESOLVED,)):
            inc = _incident(r)
            root = inc["diagnosis"].get("root_cause", "")
            score = len(q & _tokens(f"{inc['alertname']} {inc['summary']} {root}"))
            if score:
                scored.append((score, inc))
        scored.sort(key=lambda s: (-s[0], -s[1]["id"]))
        return [
            {
                "incident_id": inc["id"],
                "alertname": inc["alertname"],
                "root_cause": inc["diagnosis"].get("root_cause"),
                "action": (inc["proposed_action"] or {}).get("name"),
            }
            for _, inc in scored[:limit]
        ]
