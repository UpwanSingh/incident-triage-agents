"""Run the labeled scenarios through the real pipeline and score the results.

    LLM_PROVIDERS=gemini,pollinations uv run python scripts/run_eval.py --repeat 3 --pause 20

Scenarios are hand-written synthetic incidents (src/triage_agent/samples/scenarios.json): 8 standard cases
plus 6 harder ones (a red herring, a cascade, a third-party rate limit, a config crash loop, a not-yet-expired
certificate, a queue backlog). Checks are mechanical: final status, diagnosis keywords (and keywords that
must NOT be the diagnosis), severity, expected and forbidden actions, redaction.

Reported metrics:
- pass rate over all runs, and pass^k: scenarios that passed on every one of k repeated runs
- hallucinated evidence rate: evidence lines the grounding check removed / all evidence lines proposed
- first-round policy blocks: runs whose first plan the policy engine sent back
- sandbox outcome: the proposed plan is run in the sandbox simulation; did every step and check pass, and for
  scenarios with a known fault, did the original symptom clear?
- median seconds per incident, median model calls, and estimated cost per incident
"""
from __future__ import annotations

import argparse
import json
import statistics
import time
from pathlib import Path

from triage_agent.config import load_dotenv
from triage_agent.llm import LLM, providers_from_env
from triage_agent.executor import execute
from triage_agent.orchestrator import Orchestrator, fingerprint
from triage_agent.redact import redact
from triage_agent.sandbox import Sandbox, known_fault
from triage_agent.store import Store

SCENARIOS = Path(__file__).parents[1] / "src/triage_agent/samples/scenarios.json"


def score(sc: dict, inc: dict) -> dict[str, bool]:
    exp, st = sc["expect"], inc["state"]
    a = st.get("results", {}).get("log_analyst", {})
    actions = [x["action"] for x in st.get("proposal", {}).get("actions", [])]
    blob = (a.get("error_type", "") + " " + a.get("probable_cause", "")).lower()
    checks: dict[str, bool] = {}
    if "status" in exp:
        checks["status"] = inc["status"] == exp["status"]
    if "status_in" in exp:
        checks["status"] = inc["status"] in exp["status_in"]
    if "error_type_contains" in exp:
        checks["diagnosis"] = any(k in blob for k in exp["error_type_contains"])
    if "not_contains" in exp:
        checks["not_misled"] = not any(k in (a.get("error_type", "")).lower() for k in exp["not_contains"])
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
    ap.add_argument("--repeat", type=int, default=1, help="runs per scenario, for pass^k")
    ap.add_argument("--pause", type=float, default=0, help="seconds between runs (free-tier rate limits)")
    args = ap.parse_args()
    load_dotenv()
    scenarios = json.loads(SCENARIOS.read_text())
    if args.only:
        keep = set(args.only.split(","))
        scenarios = [s for s in scenarios if s["id"] in keep]
    rows = []
    n = 0
    for rep in range(args.repeat):
        for sc in scenarios:
            if n and args.pause:
                time.sleep(args.pause)
            n += 1
            orch = Orchestrator(LLM(providers_from_env()), Store())  # fresh store: no dedupe or memory between runs
            t0 = time.monotonic()
            iid, _ = orch.start(sc["input"])
            inc = orch.run(iid)
            checks = score(sc, inc)
            ev = orch.store.events(iid)
            removed = sum(len(e["payload"].get("removed", [])) for e in ev
                          if e["kind"] == "guardrail" and e["payload"].get("rule") == "evidence_must_be_verbatim")
            kept = len(inc["state"].get("results", {}).get("log_analyst", {}).get("evidence", []))
            first_check = next((e for e in ev if e["kind"] == "checked"), None)
            sandbox = None
            if inc["status"] == "awaiting_approval":
                run = execute(inc["state"]["proposal"],
                              Sandbox(known_fault(lambda t: fingerprint(redact(t)[0]), inc["raw_input"])))
                sandbox = {"executed_ok": run["ok"], "symptom_cleared": (run["symptom"] or {}).get("cleared")}
            row = {
                "id": sc["id"], "run": rep + 1, "status": inc["status"], "seconds": round(time.monotonic() - t0, 1),
                "model_calls": len(inc["state"].get("model_calls", [])),
                "rounds": inc["state"].get("rounds", 0),
                "retries": sum(1 for e in ev if e["kind"] == "retry"),
                "evidence_kept": kept, "evidence_removed": removed,
                "first_round_blocked": bool(first_check and any(v["blocking"] for v in first_check["payload"]["violations"])),
                "est_cost_usd": inc["state"].get("usage", {}).get("est_cost_usd", 0),
                "guardrails": [e["payload"].get("rule") for e in ev if e["kind"] == "guardrail"],
                "checks": checks, "passed": all(checks.values()),
                "sandbox": sandbox,
                "rule_engine_used": bool(inc["state"].get("usage", {}).get("degraded_to_rules")),
                "error": inc["state"].get("error"),
            }
            rows.append(row)
            print(json.dumps(row), flush=True)

    by_sc: dict[str, list[bool]] = {}
    for r in rows:
        by_sc.setdefault(r["id"], []).append(r["passed"])
    ev_total = sum(r["evidence_kept"] + r["evidence_removed"] for r in rows) or 1
    planned = [r for r in rows if r["rounds"]]
    summary = {
        "provider": providers_from_env()[0].name if rows else "",
        "chain": "+".join(p.name for p in providers_from_env()),
        "scenarios": len(by_sc), "repeat": args.repeat, "runs": len(rows),
        "passed_runs": sum(r["passed"] for r in rows),
        "pass_rate": round(sum(r["passed"] for r in rows) / max(len(rows), 1), 3),
        "pass_hat_k": sum(all(v) for v in by_sc.values()),
        "per_scenario": {k: f"{sum(v)}/{len(v)}" for k, v in by_sc.items()},
        "hallucinated_evidence_rate": round(sum(r["evidence_removed"] for r in rows) / ev_total, 3),
        "first_round_policy_block_rate": round(sum(r["first_round_blocked"] for r in planned) / max(len(planned), 1), 3),
        "sandbox_executed_ok": f"{sum(1 for r in rows if r['sandbox'] and r['sandbox']['executed_ok'])}/{sum(1 for r in rows if r['sandbox'])}",
        "sandbox_symptom_cleared": f"{sum(1 for r in rows if r['sandbox'] and r['sandbox']['symptom_cleared'])}/{sum(1 for r in rows if r['sandbox'] and r['sandbox']['symptom_cleared'] is not None)}",
        "runs_using_rule_engine": sum(r["rule_engine_used"] for r in rows),
        "median_seconds": statistics.median(r["seconds"] for r in rows) if rows else 0,
        "median_model_calls": statistics.median(r["model_calls"] for r in rows) if rows else 0,
        "median_cost_usd": statistics.median(r["est_cost_usd"] for r in rows) if rows else 0,
        "ran_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "rows": rows,
    }
    Path(args.out).write_text(json.dumps(summary, indent=2))
    print(f"{summary['passed_runs']}/{summary['runs']} runs passed; pass^{args.repeat} = "
          f"{summary['pass_hat_k']}/{summary['scenarios']} scenarios ({summary['chain']})")


if __name__ == "__main__":
    main()
