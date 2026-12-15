"""Walk the judge path on a deployed instance and fail loudly if any part of it is broken.

    uv run python scripts/smoke_live.py https://incident-triage-agents.vercel.app

It does what docs/JUDGING.md asks a judge to do: break the live service, triage it, approve the plan, check that
the health check went from 503 to 200, confirm, and verify the audit chain. It runs daily in GitHub Actions
(.github/workflows/smoke.yml) so an outage, an expired key or a spent model quota is found before a judge finds it.
One run costs about seven model calls. Exit code 0 means every step passed; anything else names the step.
"""
from __future__ import annotations

import json
import sys
import time

import httpx

SCENARIO = "db-pool"


def main(base: str, autopilot: bool = False) -> int:
    base = base.rstrip("/")
    c = httpx.Client(base_url=base, timeout=httpx.Timeout(30, read=180), headers={"user-agent": "triage-smoke-test"})
    report: list[tuple[str, bool, str]] = []

    def step(name: str, ok: bool, detail: str = "") -> bool:
        report.append((name, ok, detail))
        print(f"{'PASS' if ok else 'FAIL'}  {name}{'  ' + detail if detail else ''}", flush=True)
        return ok

    try:
        t0 = time.time()
        h = c.get("/api/health").json()
        step("health", h.get("ok") is True and h.get("storage_ok") is not False,
             f"provider={h.get('provider')} storage={h.get('storage')} quota_exhausted={h.get('quota_exhausted') or 'none'}")
        if h.get("quota_exhausted"):
            print(f"WARN  model quota spent on {', '.join(h['quota_exhausted'])}: judges will see the rule engine", flush=True)
        page = c.get("/")
        step("page loads", page.status_code == 200 and "Triage" in page.text, f"{len(page.text)} bytes")

        b = c.post("/api/target/break", json={"scenario": SCENARIO}).json()
        if not step("break the live service", b.get("health", {}).get("status") == 503, f"GET /health -> {b.get('health', {}).get('status')}"):
            return 1

        final = None
        with c.stream("POST", "/api/incidents/stream",
                      json={"input": b["input"], "target": SCENARIO, "autopilot": autopilot}) as r:
            if not step("start triage", r.status_code == 200, f"HTTP {r.status_code}"):
                return 1
            for line in r.iter_lines():
                if line.strip():
                    m = json.loads(line)
                    if m.get("type") == "final":
                        final = m
        if not step("triage finished", final is not None, f"{time.time() - t0:.0f}s so far"):
            return 1
        inc = final["incident"]
        usage = inc["state"].get("usage") or {}
        step("a plan is waiting" if not autopilot else "autopilot decided",
             inc["status"] in (("awaiting_approval",) if not autopilot else ("resolved", "awaiting_approval")),
             f"status={inc['status']} model_calls={usage.get('model_calls')} degraded_to_rules={usage.get('degraded_to_rules', False)}")
        if usage.get("degraded_to_rules"):
            print("WARN  this run fell back to the rule engine: the model quota is probably spent", flush=True)

        if inc["status"] == "awaiting_approval":
            d = c.post(f"/api/incidents/{inc['id']}/decision",
                       json={"approve": True, "note": "daily smoke test", "approver": "smoke-test",
                             "snapshot": final["snapshot"], "token": final["token"]})
            if not step("approve", d.status_code == 200, f"HTTP {d.status_code}"):
                return 1
            dj = d.json()
            live = (dj["incident"]["state"].get("execution_summary") or {}).get("target") or {}
            step("service repaired (503 -> 200, held)", live.get("before", {}).get("status") == 503
                 and live.get("after", {}).get("status") == 200 and live.get("held") is True,
                 f"{live.get('before', {}).get('status')} -> {live.get('after', {}).get('status')}")
            v = c.post(f"/api/incidents/{inc['id']}/verify",
                       json={"passed": True, "note": "smoke test", "approver": "smoke-test",
                             "snapshot": dj["snapshot"], "token": dj["token"]})
            step("confirm resolved", v.status_code == 200 and v.json().get("status") == "resolved", f"HTTP {v.status_code}")

        a = c.get("/api/audit/verify").json()
        step("audit chain intact", a.get("ok") is True, f"{a.get('entries')} entries")
        mcp = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()
        tools = [t["name"] for t in mcp.get("result", {}).get("tools", [])]
        step("MCP lists tools, none can approve", bool(tools) and not any("approve" in t for t in tools), ", ".join(tools))
    except Exception as e:  # any crash is a failed smoke test, with the reason
        step("no errors", False, repr(e)[:300])
    failed = [n for n, ok, _ in report if not ok]
    print(f"\n{len(report) - len(failed)} of {len(report)} steps passed in {time.time() - t0:.0f}s" if report else "no steps ran")
    return 1 if failed else 0


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    sys.exit(main(args[0] if args else "http://localhost:8000", autopilot="--autopilot" in sys.argv))
