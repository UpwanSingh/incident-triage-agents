"""SQLite persistence for incidents and their trace events (stdlib only)."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
    id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    status TEXT NOT NULL,
    provider TEXT NOT NULL,
    raw_input TEXT NOT NULL,
    fingerprint TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_fp ON incidents(fingerprint, created_at);
CREATE TABLE IF NOT EXISTS events (
    incident_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    ts REAL NOT NULL,
    agent TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (incident_id, seq)
);
"""


class Store:
    def __init__(self, path: str = ":memory:"):
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._listeners: list = []  # callables(event_dict), used to stream traces live
        with self._lock:
            self._db.executescript(SCHEMA)

    def create_incident(self, raw_input: str, provider: str, fingerprint: str = "") -> str:
        iid = uuid.uuid4().hex[:12]
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO incidents (id, created_at, status, provider, raw_input, fingerprint) VALUES (?,?,?,?,?,?)",
                (iid, time.time(), "running", provider, raw_input, fingerprint),
            )
        return iid

    def find_recent_by_fingerprint(self, fingerprint: str, within_s: float) -> str | None:
        with self._lock:
            row = self._db.execute(
                "SELECT id FROM incidents WHERE fingerprint=? AND created_at>? AND status NOT IN ('failed') "
                "ORDER BY created_at DESC LIMIT 1",
                (fingerprint, time.time() - within_s),
            ).fetchone()
        return row["id"] if row else None

    def memory(self, limit: int = 500) -> list[dict[str, Any]]:
        """Incidents a human has decided on: the system's long-term memory."""
        with self._lock:
            rows = self._db.execute(
                "SELECT id, status, state FROM incidents WHERE status IN ('approved','rejected','resolved','reopened') "
                "ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [{"id": r["id"], "status": r["status"], "state": json.loads(r["state"])} for r in rows]

    def metrics(self) -> dict[str, Any]:
        with self._lock:
            by_status = dict(self._db.execute("SELECT status, count(*) FROM incidents GROUP BY status").fetchall())
            by_kind = dict(self._db.execute("SELECT kind, count(*) FROM events GROUP BY kind").fetchall())
            lat = self._db.execute(
                "SELECT AVG(CAST(json_extract(payload,'$.latency_ms') AS REAL)), "
                "MAX(CAST(json_extract(payload,'$.latency_ms') AS REAL)) FROM events WHERE kind='output'"
            ).fetchone()
            durations = self._db.execute(
                "SELECT MAX(ts)-MIN(ts) FROM events WHERE kind IN ('start','gate','escalated','failed','closed') "
                "GROUP BY incident_id"
            ).fetchall()
        d = sorted(x[0] for x in durations if x[0] is not None)
        return {
            "incidents_by_status": by_status,
            "events_by_kind": by_kind,
            "agent_call_latency_ms": {"avg": round(lat[0] or 0), "max": round(lat[1] or 0)},
            "pipeline_seconds": {"p50": round(d[len(d) // 2], 1) if d else 0,
                                 "max": round(d[-1], 1) if d else 0, "n": len(d)},
        }

    def update_incident(self, iid: str, *, status: str | None = None, state: dict | None = None) -> None:
        with self._lock, self._db:
            if status is not None:
                self._db.execute("UPDATE incidents SET status=? WHERE id=?", (status, iid))
            if state is not None:
                self._db.execute("UPDATE incidents SET state=? WHERE id=?", (json.dumps(state), iid))

    def get_incident(self, iid: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM incidents WHERE id=?", (iid,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["state"] = json.loads(d["state"])
        return d

    def list_incidents(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT id, created_at, status, provider, substr(raw_input, 1, 120) AS preview "
                "FROM incidents ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def add_event(self, iid: str, agent: str, kind: str, payload: dict[str, Any]) -> None:
        ts = time.time()
        with self._lock, self._db:
            seq = self._db.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM events WHERE incident_id=?", (iid,)
            ).fetchone()[0]
            self._db.execute(
                "INSERT INTO events VALUES (?,?,?,?,?,?)",
                (iid, seq, ts, agent, kind, json.dumps(payload)),
            )
        event = {"incident_id": iid, "seq": seq, "ts": ts, "agent": agent, "kind": kind, "payload": payload}
        for listener in list(self._listeners):
            listener(event)

    def subscribe(self, listener) -> None:
        self._listeners.append(listener)

    def unsubscribe(self, listener) -> None:
        if listener in self._listeners:
            self._listeners.remove(listener)

    def restore_incident(self, inc: dict[str, Any], events: list[dict[str, Any]]) -> None:
        """Re-create an incident from a signed snapshot (serverless: another instance ran it)."""
        with self._lock, self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO incidents (id, created_at, status, provider, raw_input, fingerprint, state) "
                "VALUES (?,?,?,?,?,?,?)",
                (inc["id"], inc["created_at"], inc["status"], inc["provider"], inc["raw_input"],
                 inc.get("fingerprint", ""), json.dumps(inc["state"])),
            )
            self._db.execute("DELETE FROM events WHERE incident_id=?", (inc["id"],))
            self._db.executemany(
                "INSERT INTO events VALUES (?,?,?,?,?,?)",
                [(inc["id"], e["seq"], e["ts"], e["agent"], e["kind"], json.dumps(e["payload"])) for e in events],
            )

    def events(self, iid: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT seq, ts, agent, kind, payload FROM events WHERE incident_id=? ORDER BY seq", (iid,)
            ).fetchall()
        return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]
