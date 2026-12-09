from __future__ import annotations

import os
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse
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


class Decision(BaseModel):
    approve: bool
    note: str = Field(default="", max_length=1000)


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
    orch = orchestrator or Orchestrator(LLM(providers_from_env()), Store(os.environ.get("DB_PATH", "triage.db")))
    limiter = RateLimiter(int(os.environ.get("RATE_LIMIT_PER_MIN", "6")), 60)
    decisions_lock = threading.Lock()
    app = FastAPI(title="Incident Triage Agents", version="1.0")

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC / "index.html")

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
            bg.add_task(orch.run, iid)
        return {"id": iid, "deduplicated": dup}

    @app.get("/api/incidents")
    def list_incidents():
        return orch.store.list_incidents()

    @app.get("/api/incidents/{iid}")
    def get(iid: str):
        inc = orch.store.get_incident(iid)
        if inc is None:
            raise HTTPException(404)
        return {**inc, "events": orch.store.events(iid)}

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
            if inc is None:
                raise HTTPException(404)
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
        return {"id": iid, "status": status}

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
