"""Persistence for incidents, trace events, the audit log and rate-limit counters.

Two backends behind one class: SQLite (stdlib, the default) and Postgres (set DATABASE_URL). The SQL is written
once; `_Pg` adapts the few places the dialects differ. With Postgres every instance of the app shares the same
incidents, memory, audit chain and rate limits, so the app can run on any number of serverless instances.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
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
CREATE TABLE IF NOT EXISTS audit (
    seq INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    incident_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT NOT NULL,
    prev TEXT NOT NULL,
    hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hits (
    key TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hits ON hits(key, ts);
"""

# What goes in the audit log: every human decision and everything the executor did. Each entry carries the
# hash of the one before it, so editing or deleting any past entry breaks every hash after it.
AUDITED = {("human", "decision"), ("human", "verified"), ("executor", "dry_run"), ("executor", "rolled_back")}
GENESIS = "0" * 64


def _audit_hash(seq: int, ts: float, iid: str, actor: str, action: str, detail: str, prev: str,
                key: bytes | None = None) -> str:
    """Hash of one audit entry. With a key it is an HMAC, so someone who can write to the database but does not
    hold the server's key cannot recompute a consistent chain after editing an entry."""
    body = json.dumps([seq, ts, iid, actor, action, detail, prev]).encode()
    return hmac.new(key, body, hashlib.sha256).hexdigest() if key else hashlib.sha256(body).hexdigest()


class _Row(dict):
    """A Postgres row that reads like sqlite3.Row: by column name or by position."""

    def __getitem__(self, k):
        return list(self.values())[k] if isinstance(k, int) else super().__getitem__(k)


class _Pg:
    """The small part of the sqlite3 connection interface the store uses, on top of psycopg."""

    def __init__(self, dsn: str):
        import psycopg  # optional dependency: only needed when DATABASE_URL is set

        self._psycopg, self._dsn, self._conn, self._used = psycopg, dsn, None, 0.0
        self._open()

    def _open(self) -> None:
        self._conn = self._psycopg.connect(
            self._dsn, autocommit=True, connect_timeout=10,
            prepare_threshold=None,  # hosted Postgres sits behind a pooler, which cannot keep prepared statements
            row_factory=lambda cur: (lambda vals, names=[c.name for c in cur.description or []]: _Row(zip(names, vals))))
        self._used = time.monotonic()

    def _alive(self) -> None:
        # A serverless instance can be frozen for minutes and hosted Postgres closes idle connections.
        if self._conn.closed or self._conn.broken:
            self._open()
        elif time.monotonic() - self._used > 20:
            try:
                self._conn.execute("SELECT 1")
            except self._psycopg.Error:
                self._open()
        self._used = time.monotonic()

    def execute(self, sql: str, params: tuple = ()):
        if self._tx is None:
            self._alive()
        return self._conn.execute(sql.replace("?", "%s"), params)

    def executemany(self, sql: str, rows: list[tuple]) -> None:
        with self._conn.cursor() as cur:
            cur.executemany(sql.replace("?", "%s"), rows)

    def executescript(self, script: str) -> None:
        for stmt in script.replace(" REAL ", " DOUBLE PRECISION ").split(";"):
            if stmt.strip():
                self.execute(stmt)

    _tx = None

    def __enter__(self):
        self._alive()
        self._tx = self._conn.transaction()
        self._tx.__enter__()
        return self

    def __exit__(self, *exc):
        tx, self._tx = self._tx, None
        return tx.__exit__(*exc)


class Store:
    def __init__(self, path: str = ":memory:", *, dsn: str = "", audit_key: bytes | None = None):
        self.backend = "postgres" if dsn else "sqlite"
        self.degraded = ""
        if dsn:
            self._db = _Pg(dsn)
        else:
            self._db = sqlite3.connect(path, check_same_thread=False)
            self._db.row_factory = sqlite3.Row
        self._audit_key = audit_key
        self._lock = threading.Lock()
        self._listeners: list = []  # callables(event_dict), used to stream traces live
        with self._lock:
            self._db.executescript(SCHEMA)

    def _serialise(self, name: str) -> None:
        """Inside a transaction: make other app instances wait their turn for this name (Postgres only; one
        SQLite file has one writer already)."""
        if self.backend == "postgres":
            self._db.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (name,))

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
                "SELECT id FROM incidents WHERE fingerprint=? AND created_at>? "
                "AND status IN ('running','awaiting_approval','executing') ORDER BY created_at DESC LIMIT 1",
                (fingerprint, time.time() - within_s),
            ).fetchone()
        return row["id"] if row else None

    def last_activity(self, iid: str) -> float:
        """When this incident last recorded an event (0 if never)."""
        with self._lock:
            return self._db.execute("SELECT COALESCE(MAX(ts), 0) FROM events WHERE incident_id=?", (iid,)).fetchone()[0]

    def claim(self, iid: str, from_status: str, to_status: str) -> bool:
        """Move an incident from one status to another only if it is still in the first. The database decides,
        so two instances handling the same click cannot both win."""
        with self._lock, self._db:
            cur = self._db.execute("UPDATE incidents SET status=? WHERE id=? AND status=?", (to_status, iid, from_status))
            return cur.rowcount == 1

    def ping(self) -> bool:
        try:
            with self._lock:
                self._db.execute("SELECT 1").fetchone()
            return True
        except Exception:
            return False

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
            by_status = {r[0]: r[1] for r in self._db.execute("SELECT status, count(*) FROM incidents GROUP BY status").fetchall()}
            by_kind = {r[0]: r[1] for r in self._db.execute("SELECT kind, count(*) FROM events GROUP BY kind").fetchall()}
            ms = ("CAST(payload::json->>'latency_ms' AS DOUBLE PRECISION)" if self.backend == "postgres"
                  else "CAST(json_extract(payload,'$.latency_ms') AS REAL)")
            lat = self._db.execute(f"SELECT AVG({ms}), MAX({ms}) FROM events WHERE kind='output'").fetchone()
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
            self._serialise(iid)
            seq = self._db.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM events WHERE incident_id=?", (iid,)
            ).fetchone()[0]
            self._db.execute(
                "INSERT INTO events VALUES (?,?,?,?,?,?)",
                (iid, seq, ts, agent, kind, json.dumps(payload)),
            )
            if (agent, kind) in AUDITED:
                self._serialise("audit-chain")
                last = self._db.execute("SELECT seq, hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
                n, prev = (last["seq"] + 1, last["hash"]) if last else (1, GENESIS)
                detail = json.dumps(payload, sort_keys=True)
                self._db.execute("INSERT INTO audit VALUES (?,?,?,?,?,?,?,?)",
                                 (n, ts, iid, agent, kind, detail, prev, _audit_hash(n, ts, iid, agent, kind, detail, prev, self._audit_key)))
        event = {"incident_id": iid, "seq": seq, "ts": ts, "agent": agent, "kind": kind, "payload": payload}
        for listener in list(self._listeners):
            listener(event)

    def audit(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM audit ORDER BY seq DESC LIMIT ?", (limit,)).fetchall()
        return [{**dict(r), "detail": json.loads(r["detail"])} for r in rows]

    def verify_audit(self) -> dict[str, Any]:
        """Recompute the whole chain. Any edited, removed or reordered entry shows up as the first broken sequence number."""
        with self._lock:
            rows = self._db.execute("SELECT * FROM audit ORDER BY seq").fetchall()
        prev, expect = GENESIS, 1
        for r in rows:
            good = (r["seq"] == expect and r["prev"] == prev and
                    r["hash"] == _audit_hash(r["seq"], r["ts"], r["incident_id"], r["actor"], r["action"], r["detail"], r["prev"], self._audit_key))
            if not good:
                return {"ok": False, "entries": len(rows), "broken_at": r["seq"], "head": prev, **self._where()}
            prev, expect = r["hash"], expect + 1
        return {"ok": True, "entries": len(rows), "broken_at": None, "head": prev, **self._where()}

    def _where(self) -> dict[str, Any]:
        return {"keyed": bool(self._audit_key), "storage": self.backend,
                "shared_across_instances": self.backend == "postgres"}

    def hit(self, key: str, limit: int, window_s: float) -> bool:
        """Sliding-window rate limit kept in the database, so every instance counts the same requests."""
        now = time.time()
        with self._lock, self._db:
            key = hashlib.sha256(key.encode()).hexdigest()[:24]  # count the caller without storing their address
            self._serialise("hit:" + key)
            self._db.execute("DELETE FROM hits WHERE ts < ?", (now - window_s,))
            n = self._db.execute("SELECT count(*) FROM hits WHERE key=?", (key,)).fetchone()[0]
            if n >= limit:
                return False
            self._db.execute("INSERT INTO hits VALUES (?,?)", (key, now))
        return True

    def subscribe(self, listener) -> None:
        self._listeners.append(listener)

    def unsubscribe(self, listener) -> None:
        if listener in self._listeners:
            self._listeners.remove(listener)

    def restore_incident(self, inc: dict[str, Any], events: list[dict[str, Any]]) -> None:
        """Re-create an incident from a signed snapshot (serverless: another instance ran it)."""
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO incidents (id, created_at, status, provider, raw_input, fingerprint, state) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT (id) DO UPDATE SET created_at=excluded.created_at, "
                "status=excluded.status, provider=excluded.provider, raw_input=excluded.raw_input, "
                "fingerprint=excluded.fingerprint, state=excluded.state",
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


def open_store(audit_key: bytes | None = None) -> Store:
    """The store this deployment is configured for: Postgres when DATABASE_URL is set, else a SQLite file."""
    dsn = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or ""
    if dsn:
        try:
            return Store(dsn=dsn, audit_key=audit_key)
        except Exception as e:  # database down or unreachable: incident response must still start
            store = Store(os.environ.get("DB_PATH") or "/tmp/triage-fallback.db", audit_key=audit_key)
            store.degraded = f"Postgres unreachable ({type(e).__name__}); using a local SQLite file until restart"
            return store
    path = os.environ.get("DB_PATH") or ("/tmp/triage.db" if os.environ.get("VERCEL") else "triage.db")
    return Store(path, audit_key=audit_key)
