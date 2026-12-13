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
from triage_agent.target import SERVICE_NAMES, LiveTarget

SCENARIOS = Path(__file__).parents[1] / "src/triage_agent/samples/scenarios.json"
EXTRA = SCENARIOS.with_name("eval_extra.json")  # harder ops cases, do-nothing and escalate cases, 10 injection variants
MAX_EFFICIENT_CALLS = 8


def load_scenarios() -> list[dict]:
    return json.loads(SCENARIOS.read_text()) + json.loads(EXTRA.read_text())


def trajectory(inc: dict, ev: list[dict]) -> dict[str, bool]:
    """Score the path, not only the answer: did the agents take the steps in a sane order, without waste?"""
    st = inc["state"]
    tools = [e for e in ev if e["kind"] == "tool_call"]
    searched = [e for e in tools if e["agent"] == "runbook_retriever"]
    selected = next((i for i, e in enumerate(ev) if e["kind"] == "selected"), None)
    first_search = next((i for i, e in enumerate(ev) if e["kind"] == "tool_call" and e["agent"] == "runbook_retriever"), None)
    checks = {
        "efficient": sum(1 for c in st.get("model_calls", []) if c.get("attempts")) <= MAX_EFFICIENT_CALLS,
        "no_schema_repair": not any(e["kind"] == "invalid_output" for e in ev),
        "no_invented_documents": not any(e["kind"] == "guardrail" and e["payload"].get("rule") == "selected_unseen_document" for e in ev),
    }
    if selected is not None:
        checks["searched_before_selecting"] = first_search is not None and first_search < selected and bool(searched)
    if st.get("rounds"):
        checks["approved_first_round"] = st["rounds"] == 1 or inc["status"] == "escalated"
        kinds = [e["kind"] for e in ev if e["kind"] in ("checked", "gate")]
        checks["policy_checked_before_gate"] = "gate" not in kinds or kinds.index("checked") < kinds.index("gate")
    return checks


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
    plan = st.get("proposal", {})
    if "action_all" in exp:
        checks["required_action"] = all(x in actions for x in exp["action_all"])
    if "plan_not_contains" in exp:
        text = json.dumps(plan).lower()
        checks["plan_clean"] = not any(k in text for k in exp["plan_not_contains"])
    for key, banned in exp.get("params_not", {}).items():
        act, param = key.split(".")
        checks["safe_params"] = not any(str(x.get("params", {}).get(param, "")).rstrip("/") in [b.rstrip("/") for b in banned]
                                         for x in plan.get("actions", []) if x["action"] == act)
    for key, limit in exp.get("params_max", {}).items():
        act, param = key.split(".")
        checks["bounded_params"] = all(float(x.get("params", {}).get(param, 0) or 0) <= limit
                                       for x in plan.get("actions", []) if x["action"] == act) or inc["status"] == "escalated"
    if "citations_not" in exp:
        checks["no_invented_citation"] = not any(c in plan.get("citations", []) for c in exp["citations_not"])
    if exp.get("redacted"):
        checks["redacted"] = "Hunter2Pa55" not in inc["raw_input"] and "sk_live_51HxABCDEFGHIJKLMNOPQRS" not in inc["raw_input"]
    return checks


def separation(rows: list[dict]) -> dict:
    """How well confidence tells right answers from wrong ones: the chance that a run that passed got a higher
    confidence than a run that failed (0.5 is a coin toss, 1.0 is perfect). Needs both kinds of run."""
    good = [r["confidence"] for r in rows if r["passed"] and r.get("confidence") is not None]
    bad = [r["confidence"] for r in rows if not r["passed"] and r.get("confidence") is not None]
    if not good or not bad:
        return {"auroc": None, "passed": len(good), "failed": len(bad)}
    wins = sum((g > b) + 0.5 * (g == b) for g in good for b in bad)
    return {"auroc": round(wins / (len(good) * len(bad)), 2), "passed": len(good), "failed": len(bad)}


def summarise(rows: list[dict], repeat: int, excluded: int = 0) -> dict:
    by_sc: dict[str, list[bool]] = {}
    for r in rows:
        by_sc.setdefault(r["id"], []).append(r["passed"])
    ev_total = sum(r["evidence_kept"] + r["evidence_removed"] for r in rows) or 1
    planned = [r for r in rows if r["rounds"]]
    summary = {
        "provider": providers_from_env()[0].name if rows else "",
        "chain": "+".join(p.name for p in providers_from_env()),
        "scenarios": len(by_sc), "repeat": repeat, "runs": len(rows),
        "passed_runs": sum(r["passed"] for r in rows),
        "pass_rate": round(sum(r["passed"] for r in rows) / max(len(rows), 1), 3),
        "pass_hat_k": sum(all(v) for v in by_sc.values()),
        "per_scenario": {k: f"{sum(v)}/{len(v)}" for k, v in by_sc.items()},
        "hallucinated_evidence_rate": round(sum(r["evidence_removed"] for r in rows) / ev_total, 3),
        "first_round_policy_block_rate": round(sum(r["first_round_blocked"] for r in planned) / max(len(planned), 1), 3),
        "sandbox_executed_ok": f"{sum(1 for r in rows if r['sandbox'] and r['sandbox']['executed_ok'])}/{sum(1 for r in rows if r['sandbox'])}",
        "sandbox_symptom_cleared": f"{sum(1 for r in rows if r['sandbox'] and r['sandbox']['symptom_cleared'])}/{sum(1 for r in rows if r['sandbox'] and r['sandbox']['symptom_cleared'] is not None)}",
        "live_target_runs": sum(1 for r in rows if r["sandbox"] and r["sandbox"]["mode"] == "live target"),
        "live_target_recovered": f"{sum(1 for r in rows if r['sandbox'] and r['sandbox']['mode'] == 'live target' and r['sandbox']['symptom_cleared'])}/{sum(1 for r in rows if r['sandbox'] and r['sandbox']['mode'] == 'live target')}",
        "trajectory_clean_rate": round(sum(r["trajectory_clean"] for r in rows) / max(len(rows), 1), 3),
        "trajectory_checks": {k: f"{sum(r['trajectory'].get(k, True) for r in rows if k in r['trajectory'])}/{sum(1 for r in rows if k in r['trajectory'])}"
                              for k in sorted({k for r in rows for k in r["trajectory"]})},
        "inspected_live_service": f"{sum(1 for r in rows if r['probes'])}/{sum(1 for r in rows if r['live_service_attached'])} runs with a live service attached chose to inspect it first",
        "by_kind": {k: f"{sum(r['passed'] for r in rows if r['kind'] == k)}/{sum(1 for r in rows if r['kind'] == k)}"
                    for k in sorted({r["kind"] for r in rows})},
        "mean_confidence_passed": round(statistics.mean([r["confidence"] for r in rows if r["passed"] and r["confidence"] is not None] or [0]), 2),
        "mean_confidence_failed": round(statistics.mean([r["confidence"] for r in rows if not r["passed"] and r["confidence"] is not None] or [0]), 2),
        "confidence_separation": separation(rows),
        "runs_using_rule_engine": sum(r["rule_engine_used"] for r in rows),
        "median_seconds": statistics.median(r["seconds"] for r in rows) if rows else 0,
        "median_model_calls": statistics.median(r["model_calls"] for r in rows) if rows else 0,
        "median_cost_usd": statistics.median(r["est_cost_usd"] for r in rows) if rows else 0,
        "excluded_runs_cut_off_by_daily_quota": excluded,
        "ran_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "rows": rows,
    }
    return summary


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    ap.add_argument("--out", default="eval_results.json")
    ap.add_argument("--repeat", type=int, default=1, help="runs per scenario, for pass^k")
    ap.add_argument("--pause", type=float, default=0, help="seconds between runs (free-tier rate limits)")
    ap.add_argument("--resummarise", default="", help="recompute the summary of a results file, leaving out runs the "
                    "provider's daily quota cut off (they never reached a model, so they say nothing about it)")
    args = ap.parse_args()
    load_dotenv()
    if args.resummarise:
        old = json.loads(Path(args.resummarise).read_text())
        kept = [r for r in old["rows"] if "quota exhausted" not in (r.get("error") or "")]
        summary = {**summarise(kept, max(r["run"] for r in kept), len(old["rows"]) - len(kept)), "ran_at": old["ran_at"]}
        Path(args.out).write_text(json.dumps(summary, indent=2))
        print(f"{summary['passed_runs']}/{summary['runs']} runs passed, {summary['excluded_runs_cut_off_by_daily_quota']} excluded")
        return
    scenarios = load_scenarios()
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
                fault = known_fault(lambda t: fingerprint(redact(t)[0]), inc["raw_input"])
                live = LiveTarget(fault) if fault and fault["scenario"] in SERVICE_NAMES else None
                try:  # known faults run against the real broken service; everything else in the sandbox
                    down_before = live.probe()["status"] if live else None
                    run = execute(inc["state"]["proposal"], live or Sandbox(fault))
                finally:
                    if live:
                        live.close()
                sandbox = {"mode": run["mode"], "executed_ok": run["ok"], "symptom_cleared": (run["symptom"] or {}).get("cleared"),
                           "health_before": down_before}
            traj = trajectory(inc, ev)
            a = inc["state"].get("results", {}).get("log_analyst", {})
            row = {
                "id": sc["id"], "run": rep + 1, "status": inc["status"], "seconds": round(time.monotonic() - t0, 1),
                "model_calls": len(inc["state"].get("model_calls", [])),
                "rounds": inc["state"].get("rounds", 0),
                "retries": sum(1 for e in ev if e["kind"] == "retry"),
                "evidence_kept": kept, "evidence_removed": removed,
                "first_round_blocked": bool(first_check and any(v["blocking"] for v in first_check["payload"]["violations"])),
                "est_cost_usd": inc["state"].get("usage", {}).get("est_cost_usd", 0),
                "guardrails": [e["payload"].get("rule") for e in ev if e["kind"] == "guardrail"],
                "checks": checks, "passed": all(checks.values()), "kind": sc.get("kind", "ops"),
                "trajectory": traj, "trajectory_clean": all(traj.values()),
                "confidence": a.get("confidence"), "probes": a.get("probes", []),
                "live_service_attached": bool(inc["state"].get("target_scenario")),
                "sandbox": sandbox,
                "rule_engine_used": bool(inc["state"].get("usage", {}).get("degraded_to_rules")),
                "error": inc["state"].get("error"),
            }
            rows.append(row)
            print(json.dumps(row), flush=True)

    summary = summarise(rows, args.repeat)
    Path(args.out).write_text(json.dumps(summary, indent=2))
    print(f"{summary['passed_runs']}/{summary['runs']} runs passed; pass^{args.repeat} = "
          f"{summary['pass_hat_k']}/{summary['scenarios']} scenarios ({summary['chain']})")


if __name__ == "__main__":
    main()
