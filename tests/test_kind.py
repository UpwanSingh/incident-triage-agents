"""End to end on a real Kubernetes API server (a kind cluster in CI): the kubectl runner, least-privilege RBAC,
server-side dry run, real rollback of a bad release, and undo after a failed step.

Skipped unless KIND_E2E=1 and kubectl points at a disposable cluster. CI creates one (.github/workflows/kind.yml).
The app talks to the cluster as a service account bound to the Role in docs/SECURITY.md, through impersonation,
so these tests also prove that the Role is enough for every catalog action and blocks everything else.
"""
import json
import os
import subprocess
import time

import pytest
from fastapi.testclient import TestClient

from triage_agent.agents.mock_rules import MOCK_HANDLERS
from triage_agent.executor import execute
from triage_agent.kube import KubectlError, KubectlRunner
from triage_agent.llm import LLM, MockProvider
from triage_agent.main import create_app
from triage_agent.orchestrator import Orchestrator
from triage_agent.store import Store

pytestmark = pytest.mark.skipif(os.environ.get("KIND_E2E") != "1", reason="set KIND_E2E=1 with a disposable cluster")

NS, SA = "shop", "incident-triage"
GOOD, BAD = "nginx:1.27-alpine", "nginx:0.0.0-this-release-does-not-exist"
HERE = os.path.dirname(__file__)


def k(*args: str, check: bool = True) -> str:
    p = subprocess.run(["kubectl", *args], capture_output=True, text=True, timeout=240)
    if check and p.returncode:
        raise RuntimeError(f"kubectl {' '.join(args)}: {p.stderr}")
    return p.stdout.strip()


def apply(manifest: dict) -> None:
    p = subprocess.run(["kubectl", "apply", "-f", "-"], input=json.dumps(manifest), capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr


def deployment(name: str, image: str, replicas: int = 2) -> dict:
    labels = {"app": name}
    return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": name, "namespace": NS},
            "spec": {"replicas": replicas, "selector": {"matchLabels": labels},
                     "template": {"metadata": {"labels": labels}, "spec": {"containers": [{
                         "name": "web", "image": image, "ports": [{"containerPort": 80}],
                         "resources": {"limits": {"memory": "64Mi"}},
                         "readinessProbe": {"httpGet": {"path": "/", "port": 80}, "periodSeconds": 2}}]}}}}


@pytest.fixture(scope="module")
def cluster(tmp_path_factory):
    k("create", "namespace", NS, check=False)
    # The Role from docs/SECURITY.md, applied from the same YAML the docs show
    role_yaml = open(os.path.join(HERE, "..", "deploy", "rbac.yaml")).read()
    p = subprocess.run(["kubectl", "apply", "-f", "-"], input=role_yaml, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    # kubectl as the app's service account, and nothing more
    exe = tmp_path_factory.mktemp("bin") / "kubectl-as-app"
    exe.write_text(f'#!/bin/sh\nexec kubectl --as=system:serviceaccount:{NS}:{SA} "$@"\n')
    exe.chmod(0o755)
    return str(exe)


def wait_ready(name: str, timeout: int = 180) -> None:
    k("-n", NS, "rollout", "status", f"deployment/{name}", f"--timeout={timeout}s")


def image_of(name: str) -> str:
    return k("-n", NS, "get", f"deployment/{name}", "-o", "jsonpath={.spec.template.spec.containers[0].image}")


def test_the_app_role_is_enough_for_its_actions_and_nothing_else(cluster):
    apply(deployment("rbac-probe", "nginx:1.26-alpine"))
    wait_ready("rbac-probe")
    k("-n", NS, "set", "image", "deployment/rbac-probe", f"web={GOOD}")  # a second release, so there is one to undo
    wait_ready("rbac-probe")
    r = KubectlRunner(namespace=NS, apply=False, kubectl=cluster)
    for action, params in [("rollback_deploy", {"service": "rbac-probe"}),
                           ("scale_replicas", {"service": "rbac-probe", "replicas": 3}),
                           ("restart_service", {"service": "rbac-probe"}),
                           ("increase_memory_limit", {"service": "rbac-probe", "memory": "128Mi"})]:
        r.apply(action, params)  # server-side dry run: admitted by the API server, so RBAC allowed it
    assert image_of("rbac-probe") == GOOD  # and nothing was stored
    as_app = [cluster, "-n", NS]
    for forbidden in (["delete", "deployment/rbac-probe"], ["get", "secrets"], ["create", "deployment", "x", "--image=nginx"],
                      ["-n", "kube-system", "scale", "deployment/coredns", "--replicas=0"]):
        p = subprocess.run([*as_app, *forbidden], capture_output=True, text=True, timeout=60)
        assert p.returncode != 0 and "forbidden" in p.stderr.lower(), (forbidden, p.stderr)


def test_server_side_dry_run_is_validated_but_changes_nothing(cluster):
    apply(deployment("dry", GOOD, replicas=2))
    wait_ready("dry")
    r = KubectlRunner(namespace=NS, apply=False, kubectl=cluster)
    run = execute({"actions": [{"action": "scale_replicas", "params": {"service": "dry", "replicas": 5}, "rollback": "-"}]}, r)
    assert run["ok"] and "dry run" in run["mode"]
    assert k("-n", NS, "get", "deployment/dry", "-o", "jsonpath={.spec.replicas}") == "2"
    with pytest.raises(KubectlError, match="NotFound|not found"):
        r.apply("scale_replicas", {"service": "no-such-service", "replicas": 2})  # the API server still checks it exists


def test_a_bad_release_is_triaged_and_rolled_back_on_the_cluster(cluster, monkeypatch):
    """A release with an image that cannot be pulled. The agents (mock model) propose rollback_deploy, a human
    approves, the kubectl runner undoes the rollout, and the per-step check waits for the rollout to be ready."""
    apply(deployment("checkout-api", GOOD))
    wait_ready("checkout-api")
    k("-n", NS, "set", "image", "deployment/checkout-api", f"web={BAD}")
    time.sleep(5)
    assert image_of("checkout-api") == BAD
    pods = k("-n", NS, "get", "pods", "-l", "app=checkout-api", "-o", "jsonpath={.items[*].status.containerStatuses[*].state.waiting.reason}")
    log = (f"2026-12-15T09:00:00Z service=checkout-api level=info msg=\"deploy started: image {BAD}\"\n"
           f"2026-12-15T09:01:10Z service=checkout-api level=error err=\"FATAL: sorry, too many connections for role app\" pods={pods or 'pending'}\n"
           "2026-12-15T09:01:12Z service=checkout-api level=warn msg=\"connection pool exhausted (20/20 in use)\"\n")
    monkeypatch.setenv("RUNNER", "kubectl")
    monkeypatch.setenv("KUBECTL", cluster)
    monkeypatch.setenv("KUBECTL_APPLY", "1")
    monkeypatch.setenv("KUBE_NAMESPACE", NS)
    monkeypatch.setenv("LIVE_TARGET", "0")
    orch = Orchestrator(LLM([MockProvider(MOCK_HANDLERS)], sleep=lambda s: None), Store())
    c = TestClient(create_app(orch))
    iid = c.post("/api/incidents", json={"input": log}).json()["id"]
    inc = c.get(f"/api/incidents/{iid}").json()
    assert inc["status"] == "awaiting_approval"
    assert [a["action"] for a in inc["state"]["proposal"]["actions"]][0] == "rollback_deploy"
    d = c.post(f"/api/incidents/{iid}/decision", json={"approve": True, "approver": "kind-e2e"}).json()
    st = d["incident"]["state"]
    assert d["status"] == "approved", st.get("execution")
    step = st["execution"][0]
    assert step["status"] == "applied" and "successfully rolled out" in step["check"]["output"]
    assert "kubectl on namespace shop" in st["execution_summary"]["mode"]
    assert image_of("checkout-api") == GOOD
    wait_ready("checkout-api", 60)


def test_a_failed_step_puts_the_cluster_back_the_way_it_was(cluster):
    apply(deployment("orders-api", GOOD, replicas=2))
    wait_ready("orders-api")
    plan = {"actions": [
        {"action": "scale_replicas", "params": {"service": "orders-api", "replicas": 3}, "rollback": "scale back"},
        {"action": "increase_memory_limit", "params": {"service": "orders-api", "memory": "96Mi"}, "rollback": "old limit"},
        {"action": "restart_service", "params": {"service": "ghost-service"}}]}
    run = execute(plan, KubectlRunner(namespace=NS, apply=True, kubectl=cluster))
    assert run["failed_step"] == 3 and [s["status"] for s in run["steps"]] == ["rolled_back", "rolled_back", "failed"]
    assert k("-n", NS, "get", "deployment/orders-api", "-o", "jsonpath={.spec.replicas}") == "2"
    assert k("-n", NS, "get", "deployment/orders-api", "-o",
             "jsonpath={.spec.template.spec.containers[0].resources.limits.memory}") == "64Mi"
