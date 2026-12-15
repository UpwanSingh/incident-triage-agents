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

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Query
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from .config import load_dotenv
from .otel import to_otlp
from .mcp import MCPServer
from .kube import KubectlRunner
from .executor import execute, postmortem, verification_plan
from .sandbox import Sandbox, known_fault
from .sandbox import fault_by_id
from .target import BREAKABLE, SERVICE_NAMES, LiveTarget
from .redact import redact
from .llm import LLM, open_circuits, providers_from_env
from .orchestrator import MAX_INPUT_CHARS, Orchestrator, fingerprint
from .policy import ACTION_CATALOG, autopilot_blockers, autopilot_conditions
from .notify import notify_slack_decision
from .policy import ACTION_CATALOG as _CATALOG
from .store import Store, open_store

STATIC = Path(__file__).parent / "static"


class RunbookIn(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    text: str = Field(min_length=1, max_length=6000)


class IncidentIn(BaseModel):
    input: str = Field(min_length=1, max_length=MAX_INPUT_CHARS)
    chaos: bool = False  # inject provider outage, timeout, bad JSON and a hallucination into this run
    target: str | None = Field(default=None, max_length=40)  # scenario id from /api/target/break: which fault the live service has
    runbooks: list[RunbookIn] = Field(default_factory=list, max_length=5)  # the team's own runbooks for this run
    autopilot: bool = False  # let policy run a safe, high-confidence plan without a human (see policy.autopilot_blockers)

    def run_args(self) -> dict:
        return {"chaos": self.chaos, "target_scenario": self.target if self.target in BREAKABLE else None,
                "extra_runbooks": [r.model_dump() for r in self.runbooks]}


class BreakIn(BaseModel):
    scenario: str = Field(max_length=40)


def alerts_to_text(alerts: list[dict], common: dict) -> str:
    """Render Alertmanager alerts as log-like lines the agents already understand."""
    lines = []
    for a in alerts:
        labels = {**common, **(a.get("labels") or {})}
        ann = a.get("annotations") or {}
        svc = labels.get("service") or labels.get("job") or labels.get("app") or labels.get("namespace") or "unknown"
        parts = [a.get("startsAt", ""), f"service={svc}", "level=error", f"alert={labels.get('alertname', 'alert')}"]
        parts += [f"{k}={v}" for k, v in labels.items() if k not in ("service", "alertname")]
        parts += [f'{k}="{v}"' for k, v in ann.items() if k in ("summary", "description", "message")]
        lines.append(" ".join(p for p in parts if p))
    return "\n".join(lines)


class VerifyIn(BaseModel):
    passed: bool
    note: str = Field(default="", max_length=1000)
    approver: str = Field(default="", max_length=80)
    snapshot: str | None = None
    token: str | None = None


class Decision(BaseModel):
    approve: bool
    note: str = Field(default="", max_length=1000)
    approver: str = Field(default="", max_length=80)  # who is deciding; replaced by the token's owner when tokens are on
    # Serverless hosts may route the decision to a different instance than the one that ran
    # the incident. The client then sends back the signed snapshot it received.
    snapshot: str | None = Field(default=None, max_length=400_000)
    token: str | None = None
    # make this numbered step fail in the sandbox, to show stop-and-roll-back
    simulate_failure: int | None = Field(default=None, ge=1, le=20)


def _snapshot_key() -> bytes:
    seed = os.environ.get("SNAPSHOT_SECRET") or os.environ.get("GEMINI_API_KEY") or os.environ.get("ANTHROPIC_API_KEY")
    if not seed:
        seed = secrets.token_hex(32)  # per-process; snapshots then only verify on this instance
        os.environ["SNAPSHOT_SECRET"] = seed
    return hashlib.sha256(b"incident-snapshot:" + seed.encode()).digest()


def audit_key() -> bytes | None:
    """Key for the audit chain. Only a secret that survives restarts will do: a per-process random key would
    make yesterday's entries look tampered with."""
    seed = (os.environ.get("AUDIT_SECRET") or os.environ.get("SNAPSHOT_SECRET") or os.environ.get("GEMINI_API_KEY")
            or os.environ.get("ANTHROPIC_API_KEY"))
    return hashlib.sha256(b"audit-chain:" + seed.encode()).digest() if seed else None


def approver_tokens() -> dict[str, str]:
    """APPROVER_TOKENS="asha:long-random-token,ben:another": token -> name. Empty means open approval (demo)."""
    out = {}
    for pair in os.environ.get("APPROVER_TOKENS", "").split(","):
        name, _, token = pair.strip().partition(":")
        if name and len(token) >= 16:
            out[token] = name
    return out


def identify(request: Request, declared: str) -> dict[str, str]:
    """Who is making this decision. With tokens configured the name comes from the token and nothing else."""
    tokens = approver_tokens()
    if not tokens:
        return {"approver": declared.strip()[:80] or "anonymous", "identity": "self-declared"}
    sent = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    for token, name in tokens.items():
        if sent and hmac.compare_digest(sent.encode(), token.encode()):
            return {"approver": name, "identity": "token"}
    raise HTTPException(401, "approving needs an approver token (Authorization: Bearer ...)")


def needs_second_approver(state: dict) -> str:
    """Two different people must approve a plan with an irreversible step, or one the reviewing agent objected to."""
    if not approver_tokens() or os.environ.get("TWO_PERSON_RULE", "1") == "0":
        return ""
    acts = (state.get("proposal") or {}).get("actions", [])
    if any(_CATALOG[a["action"]].risk == "high" for a in acts if a.get("action") in _CATALOG):
        return "the plan has a high-risk, irreversible step"
    if (state.get("verification") or {}).get("verdict") == "contested":
        return "the reviewing agent did not approve this plan"
    return ""


def sign(text: str) -> str:
    return hmac.new(_snapshot_key(), text.encode(), hashlib.sha256).hexdigest()


class RateLimiter:
    """Sliding-window limit per client IP, to protect the free model tier behind the demo."""

    def __init__(self, limit: int, window_s: float):
        self.limit, self.window = limit, window_s
        self.hits: dict[str, deque[float]] = defaultdict(deque)
        self.lock = threading.Lock()

    def allow(self, key: str, store: Store | None = None) -> bool:
        if store is not None and store.backend == "postgres":  # shared by every instance
            return store.hit(key, self.limit, self.window)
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


def _origin_allowed(origin: str, host: str) -> bool:
    """Browser requests to /mcp must come from this site itself or an allowlisted origin.

    Comparing Origin with Host alone would not stop DNS rebinding (the attacker controls both), so the
    host must also be one this deployment is known by.
    """
    if origin in {o.strip() for o in os.environ.get("MCP_ALLOWED_ORIGINS", "").split(",") if o.strip()}:
        return True
    known = {"localhost", "127.0.0.1", "[::1]", "testserver"}
    for var in ("PUBLIC_URL", "VERCEL_URL", "VERCEL_PROJECT_PRODUCTION_URL", "VERCEL_BRANCH_URL"):
        v = os.environ.get(var, "").split("://", 1)[-1].strip("/")
        if v:
            known.add(v.rsplit(":", 1)[0] if v.count(":") == 1 else v)
    hostname = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    return origin.split("://", 1)[-1] == host and hostname in known


def create_app(orchestrator: Orchestrator | None = None) -> FastAPI:
    load_dotenv()
    orch = orchestrator or Orchestrator(LLM(providers_from_env()), open_store(audit_key()))
    limiter = RateLimiter(int(os.environ.get("RATE_LIMIT_PER_MIN", "6")), 60)
    decisions_lock = threading.Lock()
    app = FastAPI(title="Incident Triage Agents", version="1.0")

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("x-content-type-options", "nosniff")
        resp.headers.setdefault("x-frame-options", "DENY")
        resp.headers.setdefault("referrer-policy", "no-referrer")
        if not request.url.path.startswith(("/docs", "/redoc", "/openapi")):  # the docs pages load a CDN bundle
            resp.headers.setdefault("content-security-policy",
                                    "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                                    "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        return resp

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC / "index.html")

    @app.exception_handler(404)
    async def _debug_path(request: Request, exc):
        from fastapi.responses import JSONResponse
        return JSONResponse({"detail": getattr(exc, "detail", "Not Found"), "path": request.url.path}, status_code=404)

    @app.get("/api/health")
    def health():
        return {"ok": True, "provider": orch.llm.name, "storage": orch.store.backend,
                "storage_ok": orch.store.ping(), **({"storage_degraded": orch.store.degraded} if orch.store.degraded else {}),
                "approval": "token" if approver_tokens() else "open",
                "two_person_rule": bool(approver_tokens()) and os.environ.get("TWO_PERSON_RULE", "1") != "0",
                "slack": os.environ.get("SLACK_WEBHOOK_URL", "").startswith("https://hooks.slack.com/"),
                "quota_exhausted": open_circuits(),
                "autopilot": "on" if os.environ.get("AUTOPILOT") == "on" else "per run"}

    def run_plan(iid: str, state: dict, note: str, simulate_failure: int | None = None, autopilot: bool = False) -> str:
        """Run an approved plan (approved by a person, or by autopilot's policy) and record what happened.
        Returns the incident's new status: approved (checks pending), resolved (autopilot, fix held) or reopened."""
        status = "approved"
        fault = (fault_by_id(state["target_scenario"]) if state.get("target_scenario")
                 else known_fault(lambda t: fingerprint(redact(t)[0]), state.get("raw_input", "")))
        # A sample incident has a known fault, so it runs against a live target: a real service that is
        # really broken that way. Free-form input (unknown fault) runs in the sandbox simulation.
        target = None
        if (fault and fault["scenario"] in SERVICE_NAMES and os.getenv("LIVE_TARGET", "1") != "0"
                and os.environ.get("RUNNER") != "kubectl"):
            try:
                target = LiveTarget(fault, simulate_failure)
            except Exception:  # no socket or temp dir on this host: fall back to the sandbox
                target = None
        try:
            series = []

            def watch(phase: str, n: int) -> dict:
                """Probe the service's health n times; the page draws these as the health chart."""
                h = {}
                for _ in range(n):
                    h = target.probe()
                    series.append({"phase": phase, "status": h["status"], "failed": int(h["failed_requests"].split("/")[0])})
                    time.sleep(0.05)
                return h

            before = watch("before", 4) if target else None
            runner = target or (KubectlRunner() if os.environ.get("RUNNER") == "kubectl" else Sandbox(fault, simulate_failure))
            holds = None
            if autopilot and target:  # no human will look, so the watch window decides whether the fix stays
                def holds() -> bool:
                    watch("after", 6)
                    return all(p["status"] == 200 for p in series if p["phase"] == "after")
            elif autopilot and hasattr(runner, "symptom"):
                def holds() -> bool:
                    return bool((runner.symptom() or {"cleared": True})["cleared"])
            run = execute(state["proposal"], runner, holds)
            live = None
            if target:  # keep watching after the last step: a fix has to hold, not just pass once
                if run.get("watch_failed"):  # autopilot undid the fix: show the service back where it started
                    after = watch("after rollback", 2)
                elif autopilot and run["ok"]:  # the watch window already ran inside execute()
                    after = target.probe()
                else:
                    after = watch("after", 6)
                held = run["ok"] and all(p["status"] == 200 for p in series if p["phase"] == "after")
                live = {"before": before, "after": after, "series": series, "held": held,
                        "service": target.service.name, "requests": target.requests[-40:]}
        finally:
            if target:
                target.close()
        state["execution"] = run["steps"]
        state["execution_summary"] = {**{k: run[k] for k in ("mode", "ok", "failed_step", "symptom", "watch_failed")},
                                      "target": live, "autopilot": autopilot}
        orch.store.add_event(iid, "executor", "dry_run", {"mode": run["mode"], "ok": run["ok"], "steps": run["steps"],
                                                          "autopilot": autopilot})
        state["verification_plan"] = verification_plan(state["proposal"], state["execution"])
        if run["ok"]:
            state["verification_plan"]["sandbox"] = {
                "checks_passed": all(s_["check"]["passed"] for s_ in run["steps"]), "symptom": run["symptom"]}
            if autopilot:  # every step's check passed and the watch window held: code, not a person, closes it
                status = "resolved"
                state["verification_plan"]["status"] = "passed"
                state["verification_note"] = "autopilot: every step's check passed and the fix held through the watch window"
                orch.store.add_event(iid, "human", "verified", {"passed": True, "note": state["verification_note"],
                                                                "status": status, "approver": "autopilot", "identity": "policy"})
            else:
                orch.store.add_event(iid, "executor", "verification_pending", state["verification_plan"])
        else:  # a step failed or the fix did not hold: steps were rolled back, the incident is open again
            status = "reopened"
            state["verification_plan"]["status"] = "failed"
            state["verification_note"] = ("the fix did not hold through the watch window; every step was rolled back"
                                          if run.get("watch_failed") else
                                          f"execution failed at step {run['failed_step']}; earlier steps were rolled back")
            orch.store.add_event(iid, "executor", "rolled_back",
                                 {"failed_step": run["failed_step"], "watch_failed": run.get("watch_failed", False),
                                  "note": state["verification_note"]})
        state["postmortem"] = postmortem(iid, state, note)
        return status

    def autopilot(iid: str) -> None:
        """With autopilot on, run a plan without a human only if policy says it is safe to. Otherwise leave it
        waiting for a person, and say why."""
        inc = orch.store.get_incident(iid)
        if not inc or inc["status"] != "awaiting_approval":
            return
        state = inc["state"]
        blockers = autopilot_blockers(state)
        if blockers:
            orch.store.add_event(iid, "autopilot", "declined", {"reasons": blockers,
                                                                "note": "autopilot is on, but this plan waits for a human"})
            return
        with decisions_lock:
            if not orch.store.claim(iid, "awaiting_approval", "executing"):
                return
            try:
                who = {"approver": "autopilot", "identity": "policy"}
                state["decided_by"], state["approved_by"] = who, ["autopilot"]
                state["decision_note"] = "autopilot: every autopilot condition held"
                orch.store.add_event(iid, "human", "decision", {"status": "approved", "note": state["decision_note"], **who,
                                                                "conditions": autopilot_conditions()})
                status = run_plan(iid, state, state["decision_note"], autopilot=True)
                if status == "reopened":
                    orch.store.add_event(iid, "autopilot", "handed_to_human",
                                         {"note": "the fix did not hold and was rolled back; on-call must take over"})
                orch.store.add_event(iid, "memory", "stored",
                                     {"note": f"{status} by autopilot; future runs can retrieve it as incident:{iid}"})
                orch.store.update_incident(iid, status=status, state=state)
            except BaseException:
                orch.store.claim(iid, "executing", "awaiting_approval")
                raise
        notify_slack_decision(orch.store.get_incident(iid), "autopilot", orch.store.verify_audit())

    def run_incident(iid: str, body: "IncidentIn") -> None:
        orch.run(iid, **body.run_args())
        if body.autopilot or os.environ.get("AUTOPILOT") == "on":
            autopilot(iid)

    @app.post("/api/incidents", status_code=202)
    def create(body: IncidentIn, bg: BackgroundTasks, request: Request):
        client = request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0]
        if not limiter.allow(client, orch.store):
            raise HTTPException(429, "rate limit: try again in a minute")
        iid, dup = orch.start(body.input)
        if not dup:
            bg.add_task(run_incident, iid, body)
        return {"id": iid, "deduplicated": dup}

    @app.post("/api/incidents/stream")
    def create_stream(body: IncidentIn, request: Request):
        """Run the pipeline inside this request and stream every trace event as NDJSON.
        Works on serverless hosts, which stop background work once a response is sent."""
        client = request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0]
        if not limiter.allow(client, orch.store):
            raise HTTPException(429, "rate limit: try again in a minute")
        iid, dup = orch.start(body.input)
        q: queue.Queue = queue.Queue()

        def listener(ev):
            if ev["incident_id"] == iid:
                q.put(ev)

        def worker():
            try:
                if not dup:
                    run_incident(iid, body)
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

    def _load(iid: str, snapshot: str | None, token: str | None) -> dict:
        """Get the incident, restoring it from a signed snapshot if this instance has never seen it."""
        inc = orch.store.get_incident(iid)
        if inc is None and snapshot and token:
            if not hmac.compare_digest(sign(snapshot), token):
                raise HTTPException(403, "snapshot signature invalid")
            snap = json.loads(snapshot)
            if snap.get("id") != iid:
                raise HTTPException(400, "snapshot is for another incident")
            orch.store.restore_incident(snap, snap.pop("events", []))
            inc = orch.store.get_incident(iid)
        if inc is None:
            raise HTTPException(404, "incident not found on this instance")
        return inc

    @app.get("/api/target")
    def target_info():
        return {"breakable": [{"id": b, "service": SERVICE_NAMES[b], "title": (fault_by_id(b) or {}).get("title", b)} for b in BREAKABLE]}

    @app.post("/api/target/break")
    def target_break(b: BreakIn):
        """Start the live service, break it with the chosen fault, and return what it logs: a real incident to triage."""
        if b.scenario not in BREAKABLE:
            raise HTTPException(400, f"scenario must be one of {BREAKABLE}")
        t = LiveTarget(fault_by_id(b.scenario))
        try:
            return {"scenario": b.scenario, "service": SERVICE_NAMES[b.scenario], "health": t.probe(), "input": t.incident_log()}
        finally:
            t.close()

    @app.post("/api/incidents/{iid}/decision")
    def decide(iid: str, d: Decision, request: Request):
        who = identify(request, d.approver)
        with decisions_lock:  # one decision per incident, even under concurrent clicks
            inc = _load(iid, d.snapshot, d.token)
            if inc["status"] != "awaiting_approval":
                raise HTTPException(409, f"incident is {inc['status']}, not awaiting approval")
            state = inc["state"]
            state["decision_note"] = d.note
            status = "approved" if d.approve else "rejected"
            # The database, not this process, decides who gets to act: with several instances a double click
            # or two approvers at once must not run the plan twice.
            if not orch.store.claim(iid, "awaiting_approval", "executing"):
                raise HTTPException(409, "someone else is deciding this incident right now")
            try:
                why_two = needs_second_approver(state) if d.approve else ""
                first = state.get("first_approval")
                if why_two and not first:
                    state["first_approval"] = {**who, "note": d.note, "why": why_two}
                    orch.store.add_event(iid, "human", "decision", {"status": "first_approval", "note": d.note, **who,
                                                                    "waiting_for": "a second approver", "why": why_two})
                    orch.store.update_incident(iid, status="awaiting_approval", state=state)
                    return {"id": iid, "status": "awaiting_approval", "needs_second_approver": why_two, **_signed(iid)}
                if why_two and first["approver"] == who["approver"]:
                    raise HTTPException(409, f"a second, different approver is needed: {why_two}")
                state["approved_by"] = [x for x in [(first or {}).get("approver"), who["approver"]] if x] if d.approve else []
                state["decided_by"] = who
                orch.store.add_event(iid, "human", "decision", {"status": status, "note": d.note, **who,
                                                                **({"second_approver_for": first["approver"]} if why_two else {})})
                if d.approve:
                    status = run_plan(iid, state, d.note, d.simulate_failure)
                orch.store.add_event(iid, "memory", "stored",
                                     {"note": f"{status} plan saved; future runs can retrieve it as incident:{iid}"})
                orch.store.update_incident(iid, status=status, state=state)
            except BaseException:
                orch.store.claim(iid, "executing", "awaiting_approval")  # nothing was decided: give the incident back
                raise
        notify_slack_decision(orch.store.get_incident(iid), who["approver"], orch.store.verify_audit())
        return {"id": iid, "status": status, **_signed(iid)}

    @app.post("/api/incidents/{iid}/verify")
    def verify(iid: str, v: VerifyIn, request: Request):
        who = identify(request, v.approver)
        """A human reports whether the success checks passed. Only then is the incident resolved;
        a failed check reopens it, and memory records that this fix did not hold."""
        with decisions_lock:
            inc = _load(iid, v.snapshot, v.token)
            if inc["status"] != "approved":
                raise HTTPException(409, f"incident is {inc['status']}, not waiting for verification")
            state = inc["state"]
            status = "resolved" if v.passed else "reopened"
            if not orch.store.claim(iid, "approved", status):
                raise HTTPException(409, "someone else just recorded the verification")
            state.setdefault("verification_plan", {})["status"] = "passed" if v.passed else "failed"
            state["verification_note"] = v.note
            orch.store.add_event(iid, "human", "verified", {"passed": v.passed, "note": v.note, "status": status, **who})
            state["postmortem"] = postmortem(iid, state, state.get("decision_note", ""))
            orch.store.update_incident(iid, status=status, state=state)
        notify_slack_decision(orch.store.get_incident(iid), who["approver"], orch.store.verify_audit())
        return {"id": iid, "status": status, **_signed(iid)}

    @app.get("/api/incidents/{iid}/otel")
    def get_otel(iid: str):
        """The run as OpenTelemetry spans (OTLP/JSON, GenAI semantic conventions)."""
        inc = orch.store.get_incident(iid)
        if inc is None:
            raise HTTPException(404)
        return to_otlp(inc, orch.store.events(iid))

    @app.post("/api/otel")
    def post_otel(body: dict):
        """Same export from a signed snapshot, for serverless hosts where the run lived on another instance."""
        snap, token = body.get("snapshot") or "", body.get("token") or ""
        if not snap or not hmac.compare_digest(sign(snap), token):
            raise HTTPException(403, "snapshot signature invalid")
        inc = json.loads(snap)
        return to_otlp(inc, inc.pop("events", []))

    @app.post("/api/webhooks/alertmanager", status_code=202)
    def alertmanager(payload: dict, request: Request, bg: BackgroundTasks):
        """Accepts a Prometheus Alertmanager webhook. Firing alerts become one incident input."""
        client = request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0]
        secret = os.environ.get("WEBHOOK_TOKEN")  # set it to require "Authorization: Bearer <token>" from Alertmanager
        if secret and not hmac.compare_digest(request.headers.get("authorization", ""), f"Bearer {secret}"):
            raise HTTPException(401, "missing or wrong webhook token")
        firing = [a for a in payload.get("alerts", []) if a.get("status", payload.get("status")) == "firing"]
        if not firing:
            return {"id": None, "ignored": "no firing alerts"}
        if not limiter.allow(client, orch.store):
            raise HTTPException(429, "rate limit: try again in a minute")
        text = alerts_to_text(firing, payload.get("commonLabels") or {})
        iid, dup = orch.start(text)
        if not dup:
            bg.add_task(orch.run, iid)
        return {"id": iid, "deduplicated": dup, "alerts": len(firing)}

    @app.get("/api/audit")
    def audit(limit: int = Query(default=100, ge=1, le=500)):
        """Tamper-evident log of every human decision and everything the executor did, newest first."""
        return {"verify": orch.store.verify_audit(), "entries": orch.store.audit(limit)}

    @app.get("/api/audit/verify")
    def audit_verify():
        return orch.store.verify_audit()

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

    # ---------- MCP: the triage team as a tool for other agents ----------
    def _mcp_server(request: Request) -> MCPServer:
        client = request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0]
        # a review link only works where the incident store outlives the request (not on serverless instances)
        base = os.environ.get("PUBLIC_URL") or ("" if os.environ.get("VERCEL") else str(request.base_url).rstrip("/"))
        return MCPServer(orch, allow=lambda: limiter.allow(client), base_url=lambda: base)

    @app.post("/mcp")
    async def mcp_post(request: Request):
        from fastapi.concurrency import run_in_threadpool
        from fastapi.responses import JSONResponse, Response

        # MCP spec: validate Origin so a web page cannot drive a locally running server (DNS rebinding)
        origin = request.headers.get("origin")
        if origin and not _origin_allowed(origin, request.headers.get("host", "")):
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "origin not allowed"}}, 403)
        raw = await request.body()
        if len(raw) > 300_000:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "request too large"}}, 413)
        try:
            msg = json.loads(raw)
        except ValueError:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}, 400)
        server = _mcp_server(request)
        if isinstance(msg, list):  # batches (older protocol versions)
            replies = [r for r in [await run_in_threadpool(server.handle, m) for m in msg] if r]
            return JSONResponse(replies) if replies else Response(status_code=202)
        reply = await run_in_threadpool(server.handle, msg)
        return JSONResponse(reply) if reply else Response(status_code=202)

    @app.get("/mcp")
    def mcp_get():
        from fastapi.responses import Response

        # stateless server: no server-initiated stream
        return Response(status_code=405, headers={"allow": "POST"})

    @app.get("/api/runbooks")
    def runbooks():
        return [{"id": d.id, "title": d.title} for d in orch.runbooks.docs]

    return app


def run() -> None:
    import uvicorn

    uvicorn.run("triage_agent.main:create_app", factory=True,
                host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
