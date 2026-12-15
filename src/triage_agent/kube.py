"""A runner that applies approved plans to a real Kubernetes cluster through kubectl.

Same three-method interface as the sandbox and the live target (apply, check, undo), so the executor, the
per-step checks and the rollback logic are unchanged. Turn it on with RUNNER=kubectl.

Safety choices:
- Arguments are built as a list from fixed templates and passed without a shell. Names are checked against the
  Kubernetes name pattern first, so a parameter can never become a flag or a second command.
- By default every change is sent with --dry-run=server: the API server validates and admits it but stores
  nothing. Set KUBECTL_APPLY=1 to make changes for real. Give the app a service account that can only patch
  deployments in its own namespace (docs/SECURITY.md has the Role).
- Before a change the runner reads the current value, and undo puts exactly that value back.
- Actions that are not kubectl actions (paging, tickets, flags, certificates, host disks) are reported as manual
  steps with the catalog command to run; they are never guessed at.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from typing import Any

NAME = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")
QUANTITY = re.compile(r"^[0-9]+(\.[0-9]+)?(Ki|Mi|Gi|Ti|k|M|G|T)?$")
MUTATING = {"rollback_deploy", "scale_replicas", "restart_service", "increase_memory_limit", "expand_volume"}
MEMORY_PATH = "jsonpath={.spec.template.spec.containers[0].resources.limits.memory}"


class KubectlError(RuntimeError):
    pass


def _name(v: Any, what: str) -> str:
    v = str(v)
    if not NAME.match(v):
        raise KubectlError(f"{what} {v!r} is not a valid Kubernetes name")
    return v


class KubectlRunner:
    def __init__(self, namespace: str | None = None, apply: bool | None = None, kubectl: str | None = None, timeout: float = 150):
        self.namespace = _name(namespace or os.environ.get("KUBE_NAMESPACE", "default"), "namespace")
        self.apply_for_real = os.environ.get("KUBECTL_APPLY") == "1" if apply is None else apply
        self.kubectl = kubectl or os.environ.get("KUBECTL", "kubectl")
        self.timeout = timeout
        self.mode = f"kubectl on namespace {self.namespace}" + ("" if self.apply_for_real else " (server-side dry run: nothing is stored)")
        self.calls: list[list[str]] = []
        self._before: dict[tuple[str, str], str] = {}

    def _run(self, *args: str, mutate: bool = False) -> str:
        argv = [self.kubectl, "-n", self.namespace, *args]
        if mutate and not self.apply_for_real:
            argv.append("--dry-run=server")
        self.calls.append(argv)
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=self.timeout)  # a list, never a shell
        except (OSError, subprocess.TimeoutExpired) as e:
            raise KubectlError(f"{' '.join(argv[3:])}: {e}") from e
        if p.returncode != 0:
            raise KubectlError(f"{' '.join(argv[3:])}: {(p.stderr or p.stdout).strip()[:400]}")
        return p.stdout.strip()

    def apply(self, action: str, params: dict[str, Any]) -> str:
        if action not in MUTATING:
            return "manual step: not a kubectl action, run the catalog command shown above"
        if action == "expand_volume":
            vol, size = _name(params["volume"], "volume"), str(params["size"])
            if not QUANTITY.match(size):
                raise KubectlError(f"size {size!r} is not a Kubernetes quantity")
            return self._run("patch", "pvc", vol, "--type=merge", "-p",
                             '{"spec":{"resources":{"requests":{"storage":"%s"}}}}' % size, mutate=True)
        dep = "deployment/" + _name(params["service"], "service")
        if action == "rollback_deploy":
            return self._run("rollout", "undo", dep, mutate=True)
        if action == "restart_service":
            # What `kubectl rollout restart` does, written as a patch: rollout restart has no --dry-run flag, so
            # in dry-run mode it could not be validated by the API server (found by the kind end-to-end job).
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            return self._run("patch", dep, "--type=merge", "-p", json.dumps(
                {"spec": {"template": {"metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": stamp}}}}}), mutate=True)
        if action == "scale_replicas":
            n = int(params["replicas"])
            self._before[(action, dep)] = self._run("get", dep, "-o", "jsonpath={.spec.replicas}")
            return self._run("scale", dep, f"--replicas={n}", mutate=True)
        mem = str(params["memory"])
        if not QUANTITY.match(mem):
            raise KubectlError(f"memory {mem!r} is not a Kubernetes quantity")
        self._before[(action, dep)] = self._run("get", dep, "-o", MEMORY_PATH)
        return self._run("set", "resources", dep, f"--limits=memory={mem}", mutate=True)

    def check(self, action: str, params: dict[str, Any]) -> tuple[bool, str]:
        if action not in MUTATING:
            return True, "manual step: confirm by hand"
        if action == "expand_volume":
            return True, "capacity now " + (self._run("get", "pvc", _name(params["volume"], "volume"), "-o", "jsonpath={.status.capacity.storage}") or "?")
        dep = "deployment/" + _name(params["service"], "service")
        if not self.apply_for_real:  # nothing was stored, so there is no rollout to wait for
            return True, "dry run accepted by the API server; ready replicas: " + (self._run("get", dep, "-o", "jsonpath={.status.readyReplicas}") or "0")
        try:
            return True, self._run("rollout", "status", dep, "--timeout=120s")
        except KubectlError as e:
            return False, str(e)

    def undo(self, action: str, params: dict[str, Any], token: Any) -> str:
        if action not in MUTATING or action == "restart_service":
            return "nothing to undo"
        dep = "deployment/" + _name(params["service"], "service")
        if action == "rollback_deploy":
            return self._run("rollout", "undo", dep, mutate=True)  # undoing an undo returns to the release we left
        before = self._before.get((action, dep), "")
        if action == "scale_replicas" and before.isdigit():
            return self._run("scale", dep, f"--replicas={before}", mutate=True)
        if action == "increase_memory_limit" and QUANTITY.match(before):
            return self._run("set", "resources", dep, f"--limits=memory={before}", mutate=True)
        return "previous value unknown: not changed back, needs a human"
