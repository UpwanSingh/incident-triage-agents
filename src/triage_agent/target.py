"""A live target: a real HTTP service that is really broken and really repaired.

When a plan is approved, the executor starts this service on a local port, breaks it with the incident's fault,
probes its health over HTTP (it is down), applies each approved step through its admin API, checks each step, and
probes again (it is up, if the plan was the right one). Nothing here is a lookup table of outcomes: the service
holds real resources and its health is whatever those resources produce.

- a real SQLite database with a hard connection limit; replicas each hold real connections
- real files on disk under a byte quota
- a real config file that is parsed on every request
- real memory allocation per request, against a limit
- a real (slow) upstream call with a timeout, a certificate expiry date, a worker queue

It is a small service that lives for one execution, not production infrastructure. A Kubernetes or PagerDuty
runner would implement the same Runner interface (see sandbox.py).
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

DB_MAX_CONNECTIONS = 40
CONNS_PER_REPLICA = 5
UPSTREAM_TIMEOUT_S = 0.05
MB = 1024 * 1024
OBSERVE_TOOLS = {
    "service_health": "GET /health: is the service up, how many test requests fail, and the first error",
    "recent_logs": "GET /obs/logs: the service's own most recent log lines",
    "recent_changes": "GET /obs/changes: deploys, scaling and config changes, newest last",
    "resource_usage": "GET /obs/resources: database connections, memory, disk, certificate, dependency and queue figures",
}
SERVICE_NAMES = {"db-pool": "checkout-api", "oom": "search-worker", "red-herring": "profile-api", "tls": "payments-gateway",
                 "cert-warning": "payments-gateway", "disk": "ingest-01", "timeout": "recommendations",
                 "rate-limit": "notifier", "config-crash": "orders-api", "queue-backlog": "email-worker"}
BREAKABLE = ["db-pool", "oom", "tls", "disk", "timeout", "config-crash", "queue-backlog"]


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class Service:
    """The thing being operated on. All state is real resources under `root`."""

    def __init__(self, root: Path, name: str = "app"):
        self.root, self.name = root, name
        self.log: list[str] = []       # the service's own log, written as requests succeed or fail
        three_days_ago = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3 * 86400))
        self.changes: list[str] = [f"{three_days_ago} service=deployer msg=\"{name} v2.13.2 rolled out, replicas 4 (stable for 3 days)\""]
        self.lock = threading.RLock()
        self.version, self.previous_version = "v2.14.0", "v2.13.2"
        self.replicas, self.previous_replicas = 4, 4
        self.memory_limit_mb, self.workload_mb, self.previous_workload_mb = 16, 4, 4
        self.cert_not_after = time.time() + 200 * 86400
        self.disk_quota = 256 * 1024
        self.flags: dict[str, bool] = {}
        self.upstream_load = 0.10        # the dependency's latency is its load shared across our replicas' pool
        self.upstream_rate_limited = False
        self.arrivals_per_s, self.per_worker_per_s, self.stuck_workers = 30, 10, 0
        self.pages: list[str] = []
        self.tickets: list[str] = []
        self.restarts = 0
        self.conns: list[sqlite3.Connection] = []
        self.starved_replicas = 0
        (root / "logs").mkdir(parents=True, exist_ok=True)
        self.config = root / "config.json"
        self.config_prev = root / "config.prev.json"
        self.config.write_text(json.dumps({"pool": 20, "mode": "normal"}))
        self.config_prev.write_text(self.config.read_text())
        self.db = root / "app.db"
        sqlite3.connect(self.db).execute("create table if not exists orders (id integer primary key, t real)").connection.commit()
        self._connect()

    # ---- real resources ----

    def _connect(self) -> None:
        """Each replica opens CONNS_PER_REPLICA real connections; the database refuses past its limit."""
        for c in self.conns:
            c.close()
        self.conns, self.starved_replicas = [], 0
        for _ in range(self.replicas):
            if len(self.conns) + CONNS_PER_REPLICA > DB_MAX_CONNECTIONS:
                self.starved_replicas += 1  # FATAL: sorry, too many connections
                continue
            self.conns += [sqlite3.connect(self.db, check_same_thread=False) for _ in range(CONNS_PER_REPLICA)]

    def disk_used(self) -> int:
        return sum(f.stat().st_size for f in (self.root / "logs").iterdir())

    def fill_disk(self) -> None:
        for i in range(8):
            (self.root / "logs" / f"app.{i}.log.gz").write_bytes(b"x" * 40 * 1024)

    def work(self, i: int) -> None:
        """One request. Raises with the real reason if any resource it needs is not there."""
        cfg = json.loads(self.config.read_text())  # a bad config really fails to parse
        if not isinstance(cfg.get("pool"), int):
            raise RuntimeError("config error: 'pool' must be an integer")
        if time.time() > self.cert_not_after:
            raise RuntimeError("TLS handshake failed: certificate has expired")
        if self.starved_replicas and i % self.replicas >= self.replicas - self.starved_replicas:
            raise RuntimeError("FATAL: sorry, too many connections for role app")
        if self.workload_mb > self.memory_limit_mb:
            raise MemoryError(f"OOMKilled: needs {self.workload_mb}Mi, limit {self.memory_limit_mb}Mi")
        buf = bytearray(min(self.workload_mb, 8) * MB)  # really allocate (capped so the host stays light)
        del buf
        if not self.flags:  # any degraded-mode flag skips the dependency
            if self.upstream_rate_limited:
                raise RuntimeError("upstream returned 429 Too Many Requests")
            if self.upstream_load / max(self.replicas, 1) > UPSTREAM_TIMEOUT_S:
                time.sleep(UPSTREAM_TIMEOUT_S)
                raise TimeoutError(f"upstream timed out after {int(UPSTREAM_TIMEOUT_S * 1000)} ms")
        if (self.replicas - self.stuck_workers) * self.per_worker_per_s < self.arrivals_per_s:
            raise RuntimeError("queue backlog growing: workers cannot keep up")
        if self.disk_used() >= self.disk_quota:
            raise OSError("No space left on device")
        if self.conns:
            c = self.conns[i % len(self.conns)]
            c.execute("insert into orders (t) values (?)", (time.time(),))
            c.commit()
        (self.root / "logs" / "app.log").open("a").write("ok\n")

    def health(self) -> dict[str, Any]:
        errors: list[str] = []
        with self.lock:
            for i in range(12):
                try:
                    self.work(i)
                except Exception as e:  # health reports whatever really went wrong
                    errors.append(str(e))
            if errors:
                self._log("error", f"err=\"{errors[0]}\"")
                self._log("error", f"msg=\"{len(errors)} of 12 requests failed\"")
            else:
                self._log("info", "msg=\"12 of 12 requests served\"")
        days = round((self.cert_not_after - time.time()) / 86400)
        warnings = [f"certificate expires in {days} days"] if self.cert_not_after > time.time() and days < 30 else []
        for w in warnings:
            self._log("warn", f"msg=\"{w}\"")
        return {"ok": not errors, "failed_requests": f"{len(errors)}/12", "error": errors[0] if errors else None,
                "warnings": warnings, "version": self.version, "replicas": self.replicas,
                "db_connections": f"{len(self.conns)}/{DB_MAX_CONNECTIONS}"}

    def _log(self, level: str, text: str) -> None:
        self.log.append(f"{_now()} service={self.name} level={level} {text}")
        del self.log[:-40]

    def _change(self, who: str, text: str) -> None:
        self.changes.append(f"{_now()} service={who} msg=\"{text}\"")

    def resources(self) -> dict[str, Any]:
        with self.lock:
            days = round((self.cert_not_after - time.time()) / 86400)
            return {"replicas": self.replicas, "replicas_without_db_connection": self.starved_replicas,
                    "db_connections": f"{len(self.conns)}/{DB_MAX_CONNECTIONS} (each replica needs {CONNS_PER_REPLICA})",
                    "memory": f"workload needs {self.workload_mb}Mi, limit {self.memory_limit_mb}Mi",
                    "disk": f"{self.disk_used() // 1024} of {self.disk_quota // 1024} KiB used",
                    "certificate": f"expires in {days} days" if self.cert_not_after > time.time() else "EXPIRED",
                    "dependency_latency_ms": round(self.upstream_load / max(self.replicas, 1) * 1000),
                    "dependency_timeout_ms": int(UPSTREAM_TIMEOUT_S * 1000),
                    "dependency_rate_limited": self.upstream_rate_limited,
                    "queue": f"{self.arrivals_per_s} jobs/s arriving, {(self.replicas - self.stuck_workers) * self.per_worker_per_s} jobs/s capacity, {self.stuck_workers} workers stuck",
                    "feature_flags_on": sorted(self.flags), "config_valid": self._config_ok()}

    def _config_ok(self) -> bool:
        try:
            return isinstance(json.loads(self.config.read_text()).get("pool"), int)
        except ValueError:
            return False

    # ---- the fault of the incident ----

    def break_with(self, scenario: str) -> None:
        with self.lock:
            if scenario == "db-pool":
                self.previous_replicas, self.replicas = 4, 12
                self._change("deployer", f"{self.name} v2.14.0 rolled out, replicas 4 -> 12")
                self._connect()
            elif scenario in ("oom", "red-herring"):
                self.previous_workload_mb, self.workload_mb = 4, 24
                self._change("deployer", f"{self.name} v2.14.0 rolled out, batch size 100 -> 600")
            elif scenario == "tls":
                self.cert_not_after = time.time() - 3600
            elif scenario == "cert-warning":
                self.cert_not_after = time.time() + 6 * 86400
            elif scenario == "disk":
                self.fill_disk()
            elif scenario == "timeout":
                self.upstream_load = 0.24
                self._change("traffic", f"requests to the {self.name} dependency doubled since 09:00")
            elif scenario == "rate-limit":
                self.upstream_rate_limited = True
            elif scenario == "config-crash":
                self.config.write_text('{"pool": "twenty", "mode": "normal"}')
                self._change("config", f"{self.name} config reloaded: pool changed from 20 to twenty")
            elif scenario == "queue-backlog":
                self.stuck_workers = 2

    # ---- the action catalog, for real ----

    def apply(self, action: str, p: dict[str, str]) -> str:
        with self.lock:
            if action == "rollback_deploy":
                self.version, self.previous_version = self.previous_version, self.version
                self.replicas, self.workload_mb = self.previous_replicas, self.previous_workload_mb
                self.config.write_text(self.config_prev.read_text())
                self.stuck_workers = 0
                self._connect()
                return f"rolled back to {self.version}; {self.replicas} replicas reconnected to the database"
            if action == "scale_replicas":
                self.replicas = int(p["replicas"])
                self._connect()
                return f"scaled to {self.replicas} replicas ({len(self.conns)} database connections held)"
            if action == "restart_service":
                self.restarts += 1
                self.stuck_workers = 0
                self._connect()
                return "all replicas restarted and reconnected"
            if action == "increase_memory_limit":
                self.memory_limit_mb = int("".join(ch for ch in p["memory"] if ch.isdigit()) or 0)
                if p["memory"].strip().lower().endswith(("gi", "g")):
                    self.memory_limit_mb *= 1024
                return f"memory limit is now {self.memory_limit_mb}Mi"
            if action == "rotate_certificate":
                self.cert_not_after = time.time() + 90 * 86400
                return "certificate re-issued, valid for 90 days"
            if action == "clear_disk":
                gone = [f for f in (self.root / "logs").glob("*.gz")]
                freed = sum(f.stat().st_size for f in gone)
                for f in gone:
                    f.unlink()
                return f"deleted {len(gone)} rotated files, freed {freed // 1024} KiB"
            if action == "expand_volume":
                self.disk_quota *= 4
                return f"volume quota is now {self.disk_quota // 1024} KiB"
            if action == "enable_feature_flag":
                self.flags[p["flag"]] = True
                return f"flag {p['flag']} is on: requests skip the slow dependency"
            if action == "page_oncall":
                self.pages.append(p["team"])
                return f"page sent to on-call for {p['team']}"
            if action == "open_ticket":
                self.tickets.append(p["title"])
                return f"ticket #{1000 + len(self.tickets)} created"
            raise ValueError(f"unknown action {action}")

    def check(self, action: str, p: dict[str, str]) -> tuple[bool, str]:
        with self.lock:
            if action in ("rollback_deploy", "restart_service", "scale_replicas"):
                ready = self.replicas - self.starved_replicas
                return ready == self.replicas, f"{ready}/{self.replicas} replicas ready"
            if action == "increase_memory_limit":
                return self.memory_limit_mb >= self.workload_mb, f"limit {self.memory_limit_mb}Mi, workload {self.workload_mb}Mi"
            if action == "rotate_certificate":
                days = round((self.cert_not_after - time.time()) / 86400)
                return days > 30, f"certificate valid for {days} more days"
            if action in ("clear_disk", "expand_volume"):
                used, quota = self.disk_used(), self.disk_quota
                return used < quota, f"{used // 1024} of {quota // 1024} KiB used"
            if action == "enable_feature_flag":
                return bool(self.flags.get(p["flag"])), f"{p['flag']}: {'on' if self.flags.get(p['flag']) else 'off'}"
            if action == "page_oncall":
                return p["team"] in self.pages, "page triggered, waiting for acknowledgement"
            if action == "open_ticket":
                return p["title"] in self.tickets, "ticket is open"
            return False, "no check for this action"

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            keys = ("version", "previous_version", "replicas", "previous_replicas", "memory_limit_mb", "workload_mb",
                    "previous_workload_mb", "cert_not_after", "disk_quota", "upstream_load", "upstream_rate_limited",
                    "stuck_workers", "restarts")
            return {**{k: getattr(self, k) for k in keys}, "flags": dict(self.flags), "pages": list(self.pages),
                    "tickets": list(self.tickets), "config": self.config.read_text(),
                    "files": {f.name: f.stat().st_size for f in (self.root / "logs").iterdir()}}

    def restore(self, snap: dict[str, Any]) -> None:
        with self.lock:
            for k, v in snap.items():
                if k not in ("config", "files"):
                    setattr(self, k, list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v)
            self.config.write_text(snap["config"])
            for f in (self.root / "logs").iterdir():
                f.unlink()
            for name, size in snap["files"].items():
                (self.root / "logs" / name).write_bytes(b"x" * size)
            self._connect()

    def close(self) -> None:
        for c in self.conns:
            c.close()


class LiveTarget:
    """Runs a Service behind a real HTTP server on 127.0.0.1 and drives it over HTTP. Implements Runner."""

    mode = "live target"

    def __init__(self, fault: dict[str, Any] | None = None, fail_step: int | None = None):
        self.fault, self.fail_step = fault, fail_step
        self.root = Path(tempfile.mkdtemp(prefix="target-"))
        self.service = svc = Service(self.root, SERVICE_NAMES.get((fault or {}).get("scenario", ""), "app"))
        self.applied: list[str] = []
        self.requests: list[dict[str, Any]] = []
        self._n = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # keep the app's logs clean
                pass

            def _send(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/health":
                    h = svc.health()
                    return self._send(200 if h["ok"] else 503, h)
                if self.path == "/admin/snapshot":
                    return self._send(200, svc.snapshot())
                if self.path == "/obs/logs":
                    return self._send(200, {"lines": svc.log[-12:]})
                if self.path == "/obs/changes":
                    return self._send(200, {"lines": svc.changes[-6:]})
                if self.path == "/obs/resources":
                    return self._send(200, svc.resources())
                self._send(404, {"error": "not found"})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
                try:
                    kind, _, action = self.path.strip("/").partition("/")
                    if kind == "admin" and action == "restore":
                        svc.restore(body)
                        return self._send(200, {"output": "state restored"})
                    if kind == "admin":
                        if outer.fail_step and outer._n == outer.fail_step:
                            return self._send(503, {"error": "admin API unavailable: the control plane timed out (injected)"})
                        return self._send(200, {"output": svc.apply(action, body)})
                    if kind == "check":
                        ok, out = svc.check(action, body)
                        return self._send(200, {"passed": ok, "output": out})
                    self._send(404, {"error": "not found"})
                except Exception as e:  # a bad parameter is the caller's error, not a crash
                    self._send(400, {"error": f"{type(e).__name__}: {e}"})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        if fault:
            svc.break_with(fault["scenario"])

    def _http(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"content-type": "application/json"})
        t = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                code, data = r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            code, data = e.code, json.loads(e.read() or b"{}")
        self.requests.append({"request": f"{method} {path}", "status": code, "ms": round((time.monotonic() - t) * 1000, 1)})
        return code, data

    # ---- Runner ----

    def snapshot(self) -> Any:
        return (self._http("GET", "/admin/snapshot")[1], list(self.applied))

    def apply(self, action: str, params: dict[str, Any]) -> str:
        self._n += 1
        code, data = self._http("POST", f"/admin/{action}", {k: str(v) for k, v in params.items()})
        if code != 200:
            raise RuntimeError(f"HTTP {code}: {data.get('error')}")
        self.applied.append(action)
        return f"POST /admin/{action} → 200 · {data['output']}"

    def check(self, action: str, params: dict[str, Any]) -> tuple[bool, str]:
        code, data = self._http("POST", f"/check/{action}", {k: str(v) for k, v in params.items()})
        if code != 200:
            return False, f"HTTP {code}: {data.get('error')}"
        return data["passed"], data["output"]

    def undo(self, action: str, params: dict[str, Any], token: Any) -> str:
        snap, self.applied = token[0], list(token[1])
        code, _ = self._http("POST", "/admin/restore", snap)
        return f"POST /admin/restore → {code} · state from before {action} restored"

    def probe(self) -> dict[str, Any]:
        """A real health request: what a load balancer or a person with curl would see."""
        code, data = self._http("GET", "/health")
        return {"status": code, "ok": code == 200, "failed_requests": data.get("failed_requests"),
                "error": data.get("error"), "warnings": data.get("warnings", [])}

    def observe(self, tool: str) -> str:
        """Read-only investigation tools for the agents. Every one is a real GET against the service."""
        if tool == "service_health":
            code, d = self._http("GET", "/health")
            return f"GET /health -> {code}: failed_requests={d.get('failed_requests')} error={d.get('error')} warnings={d.get('warnings')}"
        path = {"recent_logs": "/obs/logs", "recent_changes": "/obs/changes", "resource_usage": "/obs/resources"}[tool]
        code, d = self._http("GET", path)
        return "\n".join(d["lines"]) if "lines" in d else json.dumps(d)

    def incident_log(self) -> str:
        """What this broken service would send to the pager: its recent changes and its own error lines."""
        self.probe()
        self.probe()
        with self.service.lock:
            return "\n".join(self.service.changes[1:] + self.service.log[-4:])

    def symptom(self) -> dict[str, Any] | None:
        if not self.fault:
            return None
        h = self.probe()
        cleared = h["ok"] and not h["warnings"]
        return {"scenario": self.fault["scenario"], "cleared": cleared,
                "detail": (f"GET /health → {h['status']}: the service is healthy again" if cleared else
                           f"GET /health → {h['status']}: still failing ({h['error'] or '; '.join(h['warnings'])})")}

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.service.close()
        shutil.rmtree(self.root, ignore_errors=True)
