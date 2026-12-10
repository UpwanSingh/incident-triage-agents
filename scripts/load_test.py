"""How the orchestrator behaves under concurrent incidents.

Runs N incidents through the full pipeline (all agents, policy engine, verifier, store, trace) with C at a time.
The model is the offline rule engine plus a simulated per-call latency (default 600 ms, close to the real median
per call), so this measures the orchestration layer, not a model's rate limit.

    uv run python scripts/load_test.py --incidents 60 --concurrency 1 4 12
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from triage_agent.agents.mock_rules import MOCK_HANDLERS
from triage_agent.llm import LLM, MockProvider
from triage_agent.orchestrator import Orchestrator
from triage_agent.store import Store

SCENARIOS = json.loads((Path(__file__).parents[1] / "src/triage_agent/samples/scenarios.json").read_text())


class SlowRules(MockProvider):
    def __init__(self, latency: float):
        super().__init__(MOCK_HANDLERS, name="rules")
        self.latency = latency

    def generate(self, system, prompt, timeout):
        time.sleep(self.latency)
        return super().generate(system, prompt, timeout)


def run(n: int, conc: int, latency: float) -> dict:
    orch = Orchestrator(LLM([SlowRules(latency)]), Store())

    def one(i: int) -> float:
        s = SCENARIOS[i % len(SCENARIOS)]
        t = time.monotonic()
        iid, _ = orch.start(f"{s['input']}\nrun={i}")  # unique, so dedupe does not short-circuit
        orch.run(iid)
        return time.monotonic() - t

    t0 = time.monotonic()
    with ThreadPoolExecutor(conc) as pool:
        lat = sorted(pool.map(one, range(n)))
    wall = time.monotonic() - t0
    statuses = orch.store.metrics()["incidents_by_status"]
    return {"concurrency": conc, "incidents": n, "wall_s": round(wall, 1),
            "throughput_per_min": round(n / wall * 60, 1), "p50_s": round(statistics.median(lat), 2),
            "p95_s": round(lat[int(len(lat) * 0.95) - 1], 2), "failed": statuses.get("failed", 0)}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--incidents", type=int, default=60)
    ap.add_argument("--concurrency", type=int, nargs="+", default=[1, 4, 12])
    ap.add_argument("--latency", type=float, default=0.6, help="simulated seconds per model call")
    a = ap.parse_args()
    rows = [run(a.incidents, c, a.latency) for c in a.concurrency]
    for r in rows:
        print(r)
    Path("load_results.json").write_text(json.dumps({"latency_per_call_s": a.latency, "rows": rows}, indent=2))
