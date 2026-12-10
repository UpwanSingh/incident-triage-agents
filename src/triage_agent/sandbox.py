"""A simulated environment that approved plans actually run against.

The executor talks to a `Runner`. The default is this sandbox: an in-memory model of the things the action catalog
can touch (deployments, certificates, disks, volumes, flags, pages, tickets). Each approved step is applied to it,
its verification check is run against it, and a failed step rolls back the steps before it in reverse order.

For the built-in sample incidents the fault is known (from the labelled scenarios), so the sandbox can also say
whether the symptom is still firing after the plan ran: the right fix clears it, the wrong one does not. For
free-form input the fault is unknown, so only the mechanical checks run and the human still decides.

This is a simulation and is labelled as one everywhere. A real runner (Kubernetes API, PagerDuty) implements the
same three methods.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Protocol

from .policy import NON_REMEDIATING

SCENARIOS = Path(__file__).parent / "samples" / "scenarios.json"


class Runner(Protocol):
    def apply(self, action: str, params: dict[str, Any]) -> str: ...
    def check(self, action: str, params: dict[str, Any]) -> tuple[bool, str]: ...
    def undo(self, action: str, params: dict[str, Any], token: Any) -> str: ...


def known_fault(fingerprint_of: Any, raw_input: str) -> dict[str, Any] | None:
    """If the input is one of the labelled sample incidents, return which actions cure it."""
    fp = fingerprint_of(raw_input)
    for s in json.loads(SCENARIOS.read_text()):
        if fingerprint_of(s["input"]) == fp:
            cures = [a for a in s["expect"].get("action_any", []) if a not in NON_REMEDIATING]
            return {"scenario": s["id"], "title": s["title"], "cures": cures} if cures else None
    return None


def fault_by_id(scenario_id: str) -> dict[str, Any] | None:
    """The fault for a scenario the caller named (the "Break it" button), rather than one recognised from its input."""
    for sc in json.loads(SCENARIOS.read_text()):
        if sc["id"] == scenario_id:
            cures = [a for a in sc["expect"].get("action_any", []) if a not in NON_REMEDIATING]
            return {"scenario": sc["id"], "title": sc["title"], "cures": cures} if cures else None
    return None


class Sandbox:
    """In-memory world. Deterministic, so runs are reproducible and testable."""

    def __init__(self, fault: dict[str, Any] | None = None, fail_step: int | None = None):
        self.fault, self.fail_step = fault, fail_step
        self.world: dict[str, Any] = {"deployments": {}, "certs": {}, "disks": {}, "volumes": {}, "flags": {},
                                      "pages": [], "tickets": []}
        self.applied: list[str] = []
        self._n = 0

    def _dep(self, svc: str) -> dict[str, Any]:
        return self.world["deployments"].setdefault(
            svc, {"revision": 7, "replicas": 3, "ready": 1, "memory": "512Mi", "restarts": 6})

    def snapshot(self) -> Any:
        return copy.deepcopy((self.world, self.applied))

    # ---- Runner ----

    def apply(self, action: str, params: dict[str, Any]) -> str:
        self._n += 1
        if self.fail_step == self._n:
            raise RuntimeError("simulated failure: the API server timed out while applying this step")
        p = {k: str(v) for k, v in params.items()}
        w = self.world
        if action == "rollback_deploy":
            d = self._dep(p["service"]); d["revision"] -= 1; d["ready"] = d["replicas"]; d["restarts"] = 0
            out = f"deployment.apps/{p['service']} rolled back to revision {d['revision']}"
        elif action == "scale_replicas":
            d = self._dep(p["service"]); d["replicas"] = d["ready"] = int(p["replicas"])
            out = f"deployment.apps/{p['service']} scaled to {d['replicas']}"
        elif action == "restart_service":
            d = self._dep(p["service"]); d["ready"] = d["replicas"]; d["restarts"] = 0
            out = f"deployment.apps/{p['service']} restarted"
        elif action == "increase_memory_limit":
            d = self._dep(p["service"]); d["memory"] = p["memory"]; d["ready"] = d["replicas"]; d["restarts"] = 0
            out = f"deployment.apps/{p['service']} resource requirements updated (memory={p['memory']})"
        elif action == "rotate_certificate":
            w["certs"][p["domain"]] = 90
            out = f"certificate for {p['domain']} re-issued"
        elif action == "clear_disk":
            key = f"{p['host']}:{p['path']}"
            w["disks"][key] = max(w["disks"].get(key, 96) - 40, 20)
            out = f"removed rotated files under {p['path']} on {p['host']}"
        elif action == "expand_volume":
            w["volumes"][p["volume"]] = p["size"]
            out = f"persistentvolumeclaim/{p['volume']} patched"
        elif action == "enable_feature_flag":
            w["flags"][p["flag"]] = True
            out = f"flag {p['flag']} enabled"
        elif action == "page_oncall":
            w["pages"].append(p["team"])
            out = f"page sent to on-call for {p['team']}"
        elif action == "open_ticket":
            w["tickets"].append(p["title"])
            out = f"ticket #{1000 + len(w['tickets'])} created"
        else:  # unreachable: the policy engine only lets catalog actions through
            raise RuntimeError(f"unknown action {action}")
        self.applied.append(action)
        return out

    def check(self, action: str, params: dict[str, Any]) -> tuple[bool, str]:
        p = {k: str(v) for k, v in params.items()}
        w = self.world
        if action in ("rollback_deploy", "restart_service"):
            d = self._dep(p["service"])
            return d["ready"] == d["replicas"], f'deployment "{p["service"]}" successfully rolled out ({d["ready"]}/{d["replicas"]} ready)'
        if action == "scale_replicas":
            d = self._dep(p["service"])
            return d["ready"] == int(p["replicas"]), f"readyReplicas={d['ready']}"
        if action == "increase_memory_limit":
            d = self._dep(p["service"])
            return d["restarts"] == 0, f"restartCount={d['restarts']} memory={d['memory']}"
        if action == "rotate_certificate":
            days = w["certs"].get(p["domain"], 0)
            return days > 30, f"certificate valid for {days} more days"
        if action == "clear_disk":
            pct = w["disks"].get(f"{p['host']}:{p['path']}", 96)
            return pct < 85, f"{p['path']} {pct}% used"
        if action == "expand_volume":
            return w["volumes"].get(p["volume"]) == p["size"], f"capacity={w['volumes'].get(p['volume'])}"
        if action == "enable_feature_flag":
            return bool(w["flags"].get(p["flag"])), f"{p['flag']}: {'on' if w['flags'].get(p['flag']) else 'off'}"
        if action == "page_oncall":
            return p["team"] in w["pages"], f"page to {p['team']}: triggered, waiting for acknowledgement"
        if action == "open_ticket":
            return p["title"] in w["tickets"], "ticket is open"
        return False, "no check for this action"

    def undo(self, action: str, params: dict[str, Any], token: Any) -> str:
        self.world, self.applied = copy.deepcopy(token)
        return f"restored the state from before {action}"

    # ---- the question a human would otherwise have to answer ----

    def symptom(self) -> dict[str, Any] | None:
        """For a known fault: is the original error still firing after what was applied?"""
        if not self.fault:
            return None
        cured = sorted(set(self.applied) & set(self.fault["cures"]))
        return {
            "scenario": self.fault["scenario"],
            "cleared": bool(cured),
            "detail": (f"the original error stopped after {cured[0]}" if cured else
                       "the original error is still firing: none of the applied steps addresses this fault "
                       f"(known fixes: {', '.join(self.fault['cures'])})"),
        }
