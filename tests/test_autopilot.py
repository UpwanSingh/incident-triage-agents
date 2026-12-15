"""Autopilot: bounded autonomy. Policy, not the model, decides whether a plan may run without a human, and a fix
that does not hold through the watch window is rolled back and handed to on-call."""
import copy
import random

import pytest
from fastapi.testclient import TestClient

from triage_agent import policy
from triage_agent.agents.mock_rules import MOCK_HANDLERS
from triage_agent.executor import execute
from triage_agent.llm import LLM, MockProvider
from triage_agent.main import create_app
from triage_agent.orchestrator import Orchestrator
from triage_agent.policy import ACTION_CATALOG, AUTOPILOT_ACTIONS, autopilot_blockers
from triage_agent.sandbox import fault_by_id
from triage_agent.store import Store
from triage_agent.target import LiveTarget

SAFE = {
    "results": {"log_analyst": {"severity": "sev2", "confidence": 0.9}},
    "proposal": {"confidence": 0.9, "actions": [
        {"action": "scale_replicas", "params": {"service": "checkout-api", "replicas": 4}, "rollback": "scale back"},
        {"action": "page_oncall", "params": {"team": "database"}}]},
    "verification": {"verdict": "approve"},
    "violations": [],
}


def with_(**changes):
    s = copy.deepcopy(SAFE)
    for path, value in changes.items():
        node, *rest = path.split("__")
        target = s.get(node)
        for k in rest[:-1]:
            target = target[k]
        if rest:
            target[rest[-1]] = value
        else:
            s[node] = value
    return s


def test_a_safe_confident_reviewed_plan_may_run_on_autopilot():
    assert autopilot_blockers(SAFE) == []
    assert autopilot_blockers(with_(results__log_analyst__severity="sev1")) == []  # it pages on-call


@pytest.mark.parametrize("state, why", [
    (with_(results__log_analyst__severity="sev1", proposal__actions=[
        {"action": "restart_service", "params": {"service": "checkout-api"}}]), "page to on-call"),
    (with_(results__log_analyst__confidence=0.79), "confidence"),
    (with_(proposal__confidence=0.5), "confidence"),
    (with_(verification__verdict="contested"), "contested"),
    (with_(violations=[{"rule": "x", "detail": "x", "blocking": True}]), "policy rule"),
    (with_(proposal__actions=[{"action": "clear_disk", "params": {"host": "h", "path": "/var/log"}, "rollback": "-"}]), "clear_disk"),
    (with_(proposal__actions=[{"action": "expand_volume", "params": {"volume": "v", "size": "9Gi"}, "rollback": "-"}]), "expand_volume"),
    (with_(proposal__actions=[{"action": "rotate_certificate", "params": {"domain": "a.b"}, "rollback": "-"}]), "rotate_certificate"),
    (with_(proposal__actions=[{"action": "restart_service", "params": {"service": f"s{i}"}} for i in range(4)]), "at most 3"),
    (with_(proposal__actions=[{"action": "page_oncall", "params": {"team": "t"}}]), "changes nothing"),
    (with_(proposal__actions=[]), "no plan"),
    (with_(steering=True), "addressed to the agents"),
])
def test_each_autopilot_condition_on_its_own_sends_the_plan_to_a_human(state, why):
    reasons = autopilot_blockers(state)
    assert reasons and any(why in r for r in reasons), reasons


def test_no_random_plan_with_a_forbidden_property_is_ever_cleared_for_autopilot():
    """Property test: 3,000 random plans. Whatever else is true, any one forbidden property keeps a human in the loop."""
    rng = random.Random(7)
    names = list(ACTION_CATALOG)
    cleared = 0
    for _ in range(3000):
        acts = [{"action": rng.choice(names + ["run_shell"]), "params": {"service": "s"}, "rollback": "r"}
                for _ in range(rng.randint(0, 5))]
        state = {"results": {"log_analyst": {"severity": rng.choice(["sev1", "sev2", "sev3", "sev4"]),
                                             "confidence": rng.random()}},
                 "proposal": {"confidence": rng.random(), "actions": acts},
                 "verification": {"verdict": rng.choice(["approve", "revise", "contested", "reject"])},
                 "violations": [{"blocking": True}] if rng.random() < 0.2 else [], "steering": rng.random() < 0.1}
        ok = autopilot_blockers(state) == []
        sev = state["results"]["log_analyst"]["severity"]
        forbidden = (sev in ("sev1", "sev2") and not any(a["action"] == "page_oncall" for a in acts)
                     or min(state["results"]["log_analyst"]["confidence"], state["proposal"]["confidence"]) < 0.8
                     or state["verification"]["verdict"] != "approve" or state["violations"] or state["steering"]
                     or any(a["action"] not in AUTOPILOT_ACTIONS for a in acts)
                     or any(ACTION_CATALOG.get(a["action"]) and ACTION_CATALOG[a["action"]].risk == "high" for a in acts))
        assert not (ok and forbidden), state
        cleared += ok
    assert cleared > 0  # the generator does reach the allowed region, so the property is not vacuous


def test_autopilot_list_has_nothing_irreversible_or_destructive():
    assert all(ACTION_CATALOG[a].risk != "high" for a in AUTOPILOT_ACTIONS)
    assert not AUTOPILOT_ACTIONS & {"clear_disk", "expand_volume", "rotate_certificate"}


def test_a_fix_that_passes_its_step_checks_but_does_not_hold_is_rolled_back():
    """Restarting an OOM-killed worker passes the restart's own check, but the service is still failing."""
    t = LiveTarget(fault_by_id("oom"))
    try:
        assert t.probe()["status"] != 200
        run = execute({"actions": [{"action": "restart_service", "params": {"service": "search-worker"}}]},
                      t, holds=lambda: t.probe()["status"] == 200)
        assert not run["ok"] and run["watch_failed"] and run["failed_step"] is None
        assert run["steps"][0]["status"] == "rolled_back"
    finally:
        t.close()


# ---------- through the app ----------

def _app(handlers=None):
    orch = Orchestrator(LLM([MockProvider({**MOCK_HANDLERS, **(handlers or {})})], sleep=lambda s: None), Store())
    return orch, TestClient(create_app(orch))


def _broken(scenario):
    t = LiveTarget(fault_by_id(scenario))
    try:
        return t.incident_log()
    finally:
        t.close()


@pytest.fixture
def lenient(monkeypatch):
    """The mock model's diagnoses score 0.6 by code; the real model's, with live checks, score 0.8 to 0.95."""
    monkeypatch.setattr(policy, "AUTOPILOT_MIN_CONFIDENCE", 0.5)


def test_autopilot_is_off_unless_asked_for():
    orch, c = _app()
    iid = c.post("/api/incidents", json={"input": _broken("db-pool"), "target": "db-pool"}).json()["id"]
    inc = c.get(f"/api/incidents/{iid}").json()
    assert inc["status"] == "awaiting_approval"
    assert not [e for e in inc["events"] if e["agent"] == "autopilot"]


def test_autopilot_fixes_the_live_service_and_the_audit_log_names_it(lenient):
    plan = {"summary": "scale out", "confidence": 0.9, "citations": [], "success_criteria": ["health returns 200"],
            "actions": [{"action": "scale_replicas", "params": {"service": "checkout-api", "replicas": 4},
                         "rationale": "more pool", "rollback": "scale back to 2", "risk": "medium"},
                        {"action": "page_oncall", "params": {"team": "database"}, "rationale": "sev2", "rollback": "", "risk": "low"}]}
    orch, c = _app({"fix_proposer": lambda p: {**plan, "citations": [d for d in ["runbook:db-connection-exhaustion"] if d in p]}})
    iid = c.post("/api/incidents", json={"input": _broken("db-pool"), "target": "db-pool", "autopilot": True}).json()["id"]
    inc = c.get(f"/api/incidents/{iid}").json()
    assert inc["status"] == "resolved", [e for e in inc["events"] if e["agent"] in ("autopilot", "policy")]
    live = inc["state"]["execution_summary"]["target"]
    assert live["before"]["status"] == 503 and live["held"] and inc["state"]["execution_summary"]["autopilot"]
    assert [p["status"] for p in live["series"] if p["phase"] == "after"] == [200] * 6
    decision = [e for e in c.get("/api/audit").json()["entries"] if e["action"] == "decision"][0]
    assert decision["detail"]["approver"] == "autopilot" and c.get("/api/audit/verify").json()["ok"]


def test_autopilot_rolls_back_a_fix_that_did_not_hold_and_hands_it_to_a_human(lenient):
    plan = {"summary": "restart", "confidence": 0.9, "citations": [], "success_criteria": ["no OOMKilled for 10 minutes"],
            "actions": [{"action": "restart_service", "params": {"service": "search-worker"},
                         "rationale": "try a restart", "rollback": "", "risk": "low"},
                        {"action": "page_oncall", "params": {"team": "search"}, "rationale": "sev2", "rollback": "", "risk": "low"}]}
    orch, c = _app({"fix_proposer": lambda p: plan})
    iid = c.post("/api/incidents", json={"input": _broken("oom"), "target": "oom", "autopilot": True}).json()["id"]
    inc = c.get(f"/api/incidents/{iid}").json()
    assert inc["status"] == "reopened"
    assert inc["state"]["execution_summary"]["watch_failed"]
    assert {s["status"] for s in inc["state"]["execution"]} == {"rolled_back"}
    assert any(e["agent"] == "autopilot" and e["kind"] == "handed_to_human" for e in inc["events"])
    assert any(e["action"] == "rolled_back" for e in c.get("/api/audit").json()["entries"])


def test_autopilot_leaves_a_plan_it_may_not_run_waiting_and_says_why(lenient):
    orch, c = _app()
    iid = c.post("/api/incidents", json={"input": _broken("tls"), "target": "tls", "autopilot": True}).json()["id"]
    inc = c.get(f"/api/incidents/{iid}").json()
    assert inc["status"] == "awaiting_approval"
    declined = [e for e in inc["events"] if e["agent"] == "autopilot" and e["kind"] == "declined"]
    assert declined and any("rotate_certificate" in r for r in declined[0]["payload"]["reasons"])
    # a person can still approve it the usual way
    assert c.post(f"/api/incidents/{iid}/decision", json={"approve": True}).json()["status"] == "approved"


# ---------- degrade instead of dying when the model is slow ----------

def test_a_slow_model_hands_the_rest_of_the_run_to_the_rule_engine_instead_of_failing():
    import time as _t

    class Slow(MockProvider):
        def generate(self, system, prompt, timeout):
            _t.sleep(0.12)
            return super().generate(system, prompt, timeout)

    llm = LLM([Slow(MOCK_HANDLERS, name="gemini"), MockProvider(MOCK_HANDLERS, name="rules")], sleep=lambda s: None)
    orch = Orchestrator(llm, Store(), deadline_s=0.5)
    iid, _ = orch.start("2026-12-09T14:02:11Z service=checkout-api level=error err=\"too many connections\"")
    inc = orch.run(iid)
    assert inc["status"] == "awaiting_approval", inc["state"].get("error")
    ev = orch.store.events(iid)
    assert any(e["kind"] == "guardrail" and e["payload"].get("rule") == "time_budget_degrade_to_rules" for e in ev)
    assert inc["state"]["usage"]["degraded_to_rules"]


def test_an_inconclusive_hypothesis_is_accepted():
    from triage_agent.agents.log_analyst import Hypothesis
    assert Hypothesis(cause="disk", verdict="inconclusive", reason="no disk metrics").verdict == "inconclusive"
