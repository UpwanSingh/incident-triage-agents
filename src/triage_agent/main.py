from __future__ import annotations

import hashlib
import hmac
import json
import os
import queue
import secrets
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from .config import load_dotenv
from .executor import dry_run, postmortem
from .llm import LLM, providers_from_env
from .orchestrator import MAX_INPUT_CHARS, Orchestrator
from .policy import ACTION_CATALOG
from .store import Store

STATIC = Path(__file__).parent / "static"


class IncidentIn(BaseModel):
    input: str = Field(min_length=1, max_length=MAX_INPUT_CHARS)
    chaos: bool = False  # inject provider outage, timeout, bad JSON and a hallucination into this run


class Decision(BaseModel):
    approve: bool
    note: str = Field(default="", max_length=1000)
    # Serverless hosts may route the decision to a different instance than the one that ran
    # the incident. The client then sends back the signed snapshot it received.
    snapshot: str | None = Field(default=None, max_length=400_000)
    token: str | None = None


def _snapshot_key() -> bytes:
    seed = os.environ.get("SNAPSHOT_SECRET") or os.environ.get("GEMINI_API_KEY") or os.environ.get("ANTHROPIC_API_KEY")
    if not seed:
        seed = secrets.token_hex(32)  # per-process; snapshots then only verify on this instance
        os.environ["SNAPSHOT_SECRET"] = seed
    return hashlib.sha256(b"incident-snapshot:" + seed.encode()).digest()


def sign(text: str) -> str:
    return hmac.new(_snapshot_key(), text.encode(), hashlib.sha256).hexdigest()


class RateLimiter:
    """Sliding-window limit per client IP, to protect the free model tier behind the demo."""

    def __init__(self, limit: int, window_s: float):
        self.limit, self.window = limit, window_s
        self.hits: dict[str, deque[float]] = defaultdict(deque)
        self.lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self.lock:
            q = self.hits[key]
            while q and now - q[0] > self.window:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            return True


SAMPLES = Path(__file__).parent / "samples" / "scenarios.json"


def create_app(orchestrator: Orchestrator | None = None) -> FastAPI:
    load_dotenv()
    orch = orchestrator or Orchestrator(LLM(providers_from_env()), Store(os.environ.get("DB_PATH") or ("/tmp/triage.db" if os.environ.get("VERCEL") else "triage.db")))
    limiter = RateLimiter(int(os.environ.get("RATE_LIMIT_PER_MIN", "6")), 60)
    decisions_lock = threading.Lock()
    app = FastAPI(title="Incident Triage Agents", version="1.0")

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC / "index.html")

    @app.exception_handler(404)
    async def _debug_path(request: Request, exc):
        from fastapi.responses import JSONResponse
        return JSONResponse({"detail": getattr(exc, "detail", "Not Found"), "path": request.url.path}, status_code=404)

    @app.get("/api/health")
    def health():
        return {"ok": True, "provider": orch.llm.name}

    @app.post("/api/incidents", status_code=202)
    def create(body: IncidentIn, bg: BackgroundTasks, request: Request):
        client = request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0]
        if not limiter.allow(client):
            raise HTTPException(429, "rate limit: try again in a minute")
        iid, dup = orch.start(body.input)
        if not dup:
            bg.add_task(orch.run, iid, body.chaos)
        return {"id": iid, "deduplicated": dup}

    @app.post("/api/incidents/stream")
    def create_stream(body: IncidentIn, request: Request):
        """Run the pipeline inside this request and stream every trace event as NDJSON.
        Works on serverless hosts, which stop background work once a response is sent."""
        client = request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0]
        if not limiter.allow(client):
            raise HTTPException(429, "rate limit: try again in a minute")
        iid, dup = orch.start(body.input)
        q: queue.Queue = queue.Queue()

        def listener(ev):
            if ev["incident_id"] == iid:
                q.put(ev)

        def worker():
            try:
                if not dup:
                    orch.run(iid, body.chaos)
            finally:
                q.put(None)

        def gen():
            yield json.dumps({"type": "started", "id": iid, "deduplicated": dup}) + "\n"
            for ev in orch.store.events(iid):
                yield json.dumps({"type": "event", **ev}) + "\n"
            orch.store.subscribe(listener)
            threading.Thread(target=worker, daemon=True).start()
            try:
                while True:
                    try:
                        ev = q.get(timeout=10)
                    except queue.Empty:
                        yield json.dumps({"type": "heartbeat"}) + "\n"  # keeps proxies from closing the stream
                        continue
                    if ev is None:
                        break
                    yield json.dumps({"type": "event", **ev}) + "\n"
            finally:
                orch.store.unsubscribe(listener)
            yield json.dumps({"type": "final", **_signed(iid)}) + "\n"

        return StreamingResponse(gen(), media_type="application/x-ndjson",
                                 headers={"cache-control": "no-store", "x-accel-buffering": "no"})

    def _signed(iid: str) -> dict:
        inc = orch.store.get_incident(iid)
        snap = json.dumps({**inc, "events": orch.store.events(iid)})
        return {"incident": json.loads(snap), "snapshot": snap, "token": sign(snap)}

    @app.get("/api/incidents")
    def list_incidents():
        return orch.store.list_incidents()

    @app.get("/api/incidents/{iid}")
    def get(iid: str):
        inc = orch.store.get_incident(iid)
        if inc is None:
            raise HTTPException(404)
        return {**inc, "events": orch.store.events(iid)}

    @app.get("/api/incidents/{iid}/signed")
    def get_signed(iid: str):
        if orch.store.get_incident(iid) is None:
            raise HTTPException(404)
        return _signed(iid)

    @app.get("/api/incidents/{iid}/postmortem", response_class=PlainTextResponse)
    def get_postmortem(iid: str):
        inc = orch.store.get_incident(iid)
        if inc is None or "postmortem" not in inc["state"]:
            raise HTTPException(404, "no postmortem (incident not approved)")
        return inc["state"]["postmortem"]

    @app.post("/api/incidents/{iid}/decision")
    def decide(iid: str, d: Decision):
        with decisions_lock:  # one decision per incident, even under concurrent clicks
            inc = orch.store.get_incident(iid)
            if inc is None and d.snapshot and d.token:
                if not hmac.compare_digest(sign(d.snapshot), d.token):
                    raise HTTPException(403, "snapshot signature invalid")
                snap = json.loads(d.snapshot)
                if snap.get("id") != iid:
                    raise HTTPException(400, "snapshot is for another incident")
                orch.store.restore_incident(snap, snap.pop("events", []))
                inc = orch.store.get_incident(iid)
            if inc is None:
                raise HTTPException(404, "incident not found on this instance")
            if inc["status"] != "awaiting_approval":
                raise HTTPException(409, f"incident is {inc['status']}, not awaiting approval")
            state = inc["state"]
            state["decision_note"] = d.note
            status = "approved" if d.approve else "rejected"
            orch.store.add_event(iid, "human", "decision", {"status": status, "note": d.note})
            if d.approve:
                state["execution"] = dry_run(state["proposal"])
                orch.store.add_event(iid, "executor", "dry_run", {"steps": state["execution"]})
                state["postmortem"] = postmortem(iid, state, d.note)
            orch.store.add_event(iid, "memory", "stored",
                                 {"note": f"{status} plan saved; future runs can retrieve it as incident:{iid}"})
            orch.store.update_incident(iid, status=status, state=state)
        return {"id": iid, "status": status, **_signed(iid)}

    @app.get("/api/metrics")
    def metrics():
        return orch.store.metrics()

    @app.get("/api/catalog")
    def catalog():
        return {n: {"risk": s.risk, "params": s.params, "description": s.description} for n, s in ACTION_CATALOG.items()}

    @app.get("/api/samples")
    def samples():
        import json

        return [{"id": s["id"], "title": s["title"], "input": s["input"]} for s in json.loads(SAMPLES.read_text())]

    @app.get("/api/runbooks")
    def runbooks():
        return [{"id": d.id, "title": d.title} for d in orch.runbooks.docs]

    return app


def run() -> None:
    import uvicorn

    uvicorn.run("triage_agent.main:create_app", factory=True,
                host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
