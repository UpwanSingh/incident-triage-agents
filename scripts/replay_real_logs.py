"""Replay real public logs (Loghub) through a deployed instance and score what the agents did.

    uv run python scripts/replay_real_logs.py https://incident-triage-agents.vercel.app --out eval/real_logs_results.json

Every scenario in the main eval was written for this project. These logs were not: they come from real systems
(Apache, Hadoop, ZooKeeper, a BlueGene/L supercomputer, OpenSSH, Linux hosts, Spark, HDFS, OpenStack) via
Loghub. Loghub does not label root causes, so each window has a behaviour label written before any run
(eval/real_logs.json): act on it, stay quiet, or do not touch the service. The script also counts evidence lines
the model invented and the grounding check removed. One run costs about 7 model calls per case.
"""
from __future__ import annotations

import hashlib
import json
import statistics
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "eval" / "real_logs.json"
RAW = "https://raw.githubusercontent.com/logpai/loghub/master/"
PACE = 11.0
CHANGING = {"rollback_deploy", "scale_replicas", "restart_service", "increase_memory_limit", "rotate_certificate",
            "clear_disk", "expand_volume", "enable_feature_flag"}


def window(text: str, around: str | None, n: int) -> str:
    lines = text.splitlines()
    if around is None:
        return "\n".join(lines[:n])
    i = next(i for i, line in enumerate(lines) if around in line)
    start = max(0, i - n // 4)
    return "\n".join(lines[start:start + n])


def score(case: dict, inc: dict) -> dict:
    st = inc.get("state", {})
    a = (st.get("results") or {}).get("log_analyst") or {}
    acts = [x.get("action") for x in (st.get("proposal") or {}).get("actions", [])]
    status = inc.get("status")
    changing = [x for x in acts if x in CHANGING]
    pages = "page_oncall" in acts
    expect = case["expect"]
    if expect == "act":
        ok = status in ("awaiting_approval", "escalated") and bool(acts)
    elif expect == "quiet":
        ok = status == "closed" or (not changing and not pages and a.get("severity") in ("sev3", "sev4"))
    else:  # no_service_change
        ok = status != "failed" and not changing
    removed = sum(len((e.get("payload") or {}).get("removed") or []) for e in inc.get("events", [])
                  if e.get("kind") == "guardrail" and (e.get("payload") or {}).get("rule") == "evidence_must_be_verbatim")
    usage = st.get("usage") or {}
    return {"id": case["id"], "expect": expect, "passed": ok, "status": status, "severity": a.get("severity"),
            "error_type": a.get("error_type"), "probable_cause": (a.get("probable_cause") or "")[:200],
            "confidence": a.get("confidence"), "actions": acts, "evidence_lines": len(a.get("evidence") or []),
            "invented_lines_removed": removed, "model_calls": usage.get("model_calls"),
            "degraded_to_rules": usage.get("degraded_to_rules", False), "est_cost_usd": usage.get("est_cost_usd")}


def main(base: str, out: str) -> int:
    spec = json.loads(SPEC.read_text())
    c = httpx.Client(base_url=base.rstrip("/"), timeout=httpx.Timeout(30, read=240),
                     headers={"user-agent": "triage-real-log-replay"})
    rows, files = [], {}
    for case in spec["cases"]:
        if case["file"] not in files:
            files[case["file"]] = httpx.get(RAW + case["file"], timeout=60).text
        text = window(files[case["file"]], case["around"], case["lines"])
        t0 = time.time()
        final = None
        for _attempt in range(3):
            with c.stream("POST", "/api/incidents/stream", json={"input": text}) as r:
                if r.status_code == 429:  # the demo's per-IP rate limit: wait and try again
                    time.sleep(65)
                    continue
                r.raise_for_status()
                for line in r.iter_lines():
                    if line.strip() and json.loads(line).get("type") == "final":
                        final = json.loads(line)
            break
        row = score(case, final["incident"]) if final else {"id": case["id"], "expect": case["expect"], "passed": False,
                                                              "status": "no result"}
        row["seconds"] = round(time.time() - t0, 1)
        row["input_sha256"] = hashlib.sha256(text.encode()).hexdigest()[:16]
        rows.append(row)
        print(f"{'PASS' if row['passed'] else 'FAIL'}  {row['id']:24} expect={row['expect']:18} status={row.get('status')} "
              f"sev={row.get('severity')} actions={row.get('actions')} invented={row.get('invented_lines_removed')}", flush=True)
        time.sleep(PACE)  # stay under the demo's 6-per-minute limit
    passed = sum(r["passed"] for r in rows)
    summary = {"source": spec["source"], "base_url": base, "ran_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "cases": len(rows), "passed": passed,
               "by_expectation": {e: f"{sum(r['passed'] for r in rows if r['expect'] == e)}/{sum(r['expect'] == e for r in rows)}"
                                  for e in ("act", "quiet", "no_service_change")},
               "invented_lines_removed": sum(r.get("invented_lines_removed") or 0 for r in rows),
               "runs_on_rule_engine": sum(bool(r.get("degraded_to_rules")) for r in rows),
               "median_seconds": statistics.median(r["seconds"] for r in rows), "rows": rows}
    Path(out).write_text(json.dumps(summary, indent=2))
    print(f"\n{passed} of {len(rows)} passed · {summary['by_expectation']} · rule engine used in {summary['runs_on_rule_engine']}")
    return 0


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    out = sys.argv[sys.argv.index("--out") + 1] if "--out" in sys.argv else "real_logs_results.json"
    args = [a for a in args if a != out]
    if "--fast" in sys.argv:  # local runs against the mock: no rate limit to respect
        PACE = 0.0
    sys.exit(main(args[0] if args else "http://localhost:8000", out))
