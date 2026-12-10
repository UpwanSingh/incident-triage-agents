from fastapi.testclient import TestClient

from triage_agent.main import create_app

from conftest import LOG


def rpc(client, method, params=None, mid=1):
    body = {"jsonrpc": "2.0", "id": mid, "method": method}
    if params is not None:
        body["params"] = params
    r = client.post("/mcp", json=body, headers={"accept": "application/json, text/event-stream"})
    assert r.status_code == 200, r.text
    return r.json()


def test_mcp_handshake_and_tool_list(make):
    orch, _ = make()
    c = TestClient(create_app(orch))
    init = rpc(c, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
    assert init["result"]["protocolVersion"] == "2025-06-18"
    assert init["result"]["capabilities"]["tools"] is not None
    assert c.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
    names = {t["name"] for t in rpc(c, "tools/list")["result"]["tools"]}
    assert names == {"triage_incident", "search_runbooks", "get_incident", "list_actions"}
    assert not any("approve" in n or "execute" in n for n in names)  # the human gate cannot be bypassed over MCP
    assert c.get("/mcp").status_code == 405


def test_mcp_triage_returns_plan_but_runs_nothing(make):
    orch, _ = make()
    c = TestClient(create_app(orch))
    res = rpc(c, "tools/call", {"name": "triage_incident", "arguments": {"logs": LOG}})["result"]
    data = res["structuredContent"]
    assert not res["isError"] and data["status"] == "awaiting_approval"
    assert data["plan"] and data["diagnosis"]["service"] == "checkout-api"
    assert "human must approve" in data["next_step"] and f"?incident={data['id']}" in data["next_step"]
    assert "execution" not in orch.store.get_incident(data["id"])["state"]
    got = rpc(c, "tools/call", {"name": "get_incident", "arguments": {"id": data["id"]}})["result"]["structuredContent"]
    assert got["id"] == data["id"]


def test_mcp_errors_and_search(make):
    orch, _ = make()
    c = TestClient(create_app(orch))
    assert rpc(c, "tools/call", {"name": "nope", "arguments": {}})["error"]["code"] == -32602
    assert rpc(c, "tools/call", {"name": "triage_incident", "arguments": {}})["error"]["code"] == -32602
    assert rpc(c, "bogus/method")["error"]["code"] == -32601
    assert c.post("/mcp", content=b"{not json").json()["error"]["code"] == -32700
    hits = rpc(c, "tools/call", {"name": "search_runbooks", "arguments": {"query": "too many connections"}})["result"]["structuredContent"]["results"]
    assert hits and hits[0]["id"]
    assert "rollback_deploy" in rpc(c, "tools/call", {"name": "list_actions"})["result"]["structuredContent"]


def test_security_headers_origin_check_and_webhook_token(make, monkeypatch):
    orch, _ = make()
    c = TestClient(create_app(orch))
    h = c.get("/api/health").headers
    assert h["x-content-type-options"] == "nosniff" and "frame-ancestors 'none'" in h["content-security-policy"]
    body = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    assert c.post("/mcp", json=body, headers={"origin": "https://evil.example"}).status_code == 403
    assert c.post("/mcp", json=body, headers={"origin": "http://testserver"}).status_code == 200
    # DNS rebinding: Origin and Host agree but the host is not one this deployment is known by
    assert c.post("/mcp", json=body, headers={"origin": "http://rebind.evil.example", "host": "rebind.evil.example"}).status_code == 403
    assert c.post("/mcp", content=b"x" * 300_001).status_code == 413
    monkeypatch.setenv("WEBHOOK_TOKEN", "t0ken")
    alert = {"status": "firing", "alerts": [{"status": "firing", "labels": {"alertname": "X", "service": "api"}}]}
    assert c.post("/api/webhooks/alertmanager", json=alert).status_code == 401
    assert c.post("/api/webhooks/alertmanager", json=alert, headers={"authorization": "Bearer t0ken"}).status_code == 202
