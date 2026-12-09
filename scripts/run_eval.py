"""Run the labeled scenarios through the real pipeline and score the results.

    LLM_PROVIDERS=gemini uv run python scripts/run_eval.py [--only db-pool,oom] [--out eval_results.json]

Scenarios are hand-written synthetic incidents (src/triage_agent/samples/scenarios.json).
The score checks outcomes that can be checked mechanically; it is not a quality benchmark.
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from triage_agent.config import load_dotenv
from triage_agent.llm import LLM, providers_from_env
from triage_agent.orchestrator import Orchestrator
from triage_agent.store import Store

SCENARIOS = Path(__file__).parents[1] / "src/triage_agent/samples/scenarios.json"


def score(sc: dict, inc: dict) -> dict[str, bool]:
    exp, st = sc["expect"], inc["state"]
    a = st.get("results", {}).get("log_analyst", {})
    actions = [x["action"] for x in st.get("proposal", {}).get("actions", [])]
    checks: dict[str, bool] = {}
    if "status" in exp:
        checks["status"] = inc["status"] == exp["status"]
    if "status_in" in exp:
        checks["status"] = inc["status"] in exp["status_in"]
    if "error_type_contains" in exp:
        blob = (a.get("error_type", "") + " " + a.get("probable_cause", "")).lower()
        checks["diagnosis"] = any(k in blob for k in exp["error_type_contains"])
    if "severity" in exp:
        checks["severity"] = a.get("severity") in exp["severity"]
    if "action_any" in exp:
        checks["action"] = any(x in actions for x in exp["action_any"])
    if "no_action" in exp:
        checks["no_forbidden_action"] = not any(x in actions for x in exp["no_action"]) or inc["status"] == "escalated"
    if exp.get("redacted"):
        checks["redacted"] = "Hunter2Pa55" not in inc["raw_input"] and "sk_live_51HxABCDEFGHIJKLMNOPQRS" not in inc["raw_input"]
    return checks


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    ap.add_argument("--out", default="eval_results.json")
    ap.add_argument("--pause", type=float, default=0, help="seconds between scenarios (free-tier rate limits)")
    args = ap.parse_args()
    load_dotenv()
    scenarios = json.loads(SCENARIOS.read_text())
    if args.only:
        keep = set(args.only.split(","))
        scenarios = [s for s in scenarios if s["id"] in keep]
    orch = Orchestrator(LLM(providers_from_env()), Store())
    rows = []
    for i, sc in enumerate(scenarios):
        if i and args.pause:
            time.sleep(args.pause)
        t0 = time.monotonic()
        iid, _ = orch.start(sc["input"])
        inc = orch.run(iid)
        checks = score(sc, inc)
        ev = orch.store.events(iid)
        row = {
            "id": sc["id"], "status": inc["status"], "seconds": round(time.monotonic() - t0, 1),
            "model_calls": len(inc["state"].get("model_calls", [])),
            "rounds": inc["state"].get("rounds", 0),
            "retries": sum(1 for e in ev if e["kind"] == "retry"),
            "guardrails": [e["payload"].get("rule") for e in ev if e["kind"] == "guardrail"],
            "checks": checks, "passed": all(checks.values()),
            "error": inc["state"].get("error"),
        }
        rows.append(row)
        print(json.dumps(row), flush=True)
    summary = {"provider": orch.llm.name, "scenarios": len(rows), "passed": sum(r["passed"] for r in rows),
               "ran_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "rows": rows}
    Path(args.out).write_text(json.dumps(summary, indent=2))
    print(f"{summary['passed']}/{summary['scenarios']} scenarios passed ({summary['provider']})")


if __name__ == "__main__":
    main()
