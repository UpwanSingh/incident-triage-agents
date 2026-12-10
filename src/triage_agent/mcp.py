"""A Model Context Protocol (MCP) server, so other agents (Claude, Cursor, an on-call bot) can use the triage
team as a tool.

Transport: stateless Streamable HTTP. Each POST /mcp carries one JSON-RPC message and gets one JSON reply, so it
runs on serverless hosts with no session store. No SDK dependency: the protocol surface used here is small.

Safety: there is deliberately no tool to approve or execute a plan. An agent can ask for a diagnosis and a
policy-checked plan, but the human gate stays with a person in the UI.
"""

from __future__ import annotations

import json
from typing import Any, Callable

from .policy import ACTION_CATALOG

SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
SERVER_INFO = {"name": "incident-triage-agents", "version": "1.0"}

TOOLS = [
    {
        "name": "triage_incident",
        "title": "Triage an incident",
        "description": (
            "Run the five-agent triage pipeline on raw logs or an alert. Returns the diagnosis with verbatim "
            "evidence, severity, a remediation plan built only from a fixed action catalog and checked by a policy "
            "engine and an adversarial verifier, plus success criteria. Nothing is executed: a human must approve "
            "the plan in the web UI."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"logs": {"type": "string", "description": "Raw log lines, an alert, or an incident description"}},
            "required": ["logs"],
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "search_runbooks",
        "title": "Search runbooks and past incidents",
        "description": "BM25 search over the team's runbooks. Returns ids, titles and the best-matching text.",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}, "k": {"type": "integer", "minimum": 1, "maximum": 5}},
            "required": ["query"],
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "get_incident",
        "title": "Get an incident",
        "description": "Status, diagnosis and plan of an incident this server triaged (by id).",
        "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "list_actions",
        "title": "List remediation actions",
        "description": "The fixed catalog of actions a plan may use, with risk level and parameters.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
]


def summarize(inc: dict[str, Any], base_url: str = "") -> dict[str, Any]:
    """The parts of an incident another agent needs, without the full trace."""
    st = inc.get("state") or {}
    res, prop, ver = st.get("results") or {}, st.get("proposal") or {}, st.get("verification") or {}
    analysis = res.get("log_analyst") or {}
    out = {
        "id": inc["id"],
        "status": inc["status"],
        "incident_kind": (st.get("plan") or {}).get("incident_kind"),
        "diagnosis": {k: analysis.get(k) for k in ("service", "error_type", "severity", "probable_cause", "evidence") if k in analysis},
        "plan_summary": prop.get("summary"),
        "plan": [{"action": a.get("action"), "params": a.get("params"), "rationale": a.get("rationale"),
                  "rollback": a.get("rollback")} for a in prop.get("actions", [])],
        "citations": prop.get("citations", []),
        "success_criteria": prop.get("success_criteria", []),
        "verifier": {k: ver.get(k) for k in ("verdict", "issues", "confidence") if k in ver},
        "usage": st.get("usage"),
        "next_step": (
            "A human must approve this plan before anything runs."
            + (f" Review it at {base_url}/?incident={inc['id']}" if base_url else
               " To review and approve, paste the same logs into the web UI.")
            if inc["status"] == "awaiting_approval" else None
        ),
    }
    if st.get("error"):
        out["error"] = st["error"]
    return {k: v for k, v in out.items() if v not in (None, {}, [])}


class MCPServer:
    def __init__(self, orch, allow: Callable[[], bool] = lambda: True, base_url: Callable[[], str] = lambda: ""):
        self.orch, self.allow, self.base_url = orch, allow, base_url

    def handle(self, msg: Any) -> dict[str, Any] | None:
        """One JSON-RPC message in, one reply out (None for notifications)."""
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
            return _err(msg.get("id") if isinstance(msg, dict) else None, -32600, "invalid request")
        mid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
        if "id" not in msg:  # notification, e.g. notifications/initialized
            return None
        try:
            if method == "initialize":
                asked = params.get("protocolVersion")
                return _ok(mid, {
                    "protocolVersion": asked if asked in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0],
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": SERVER_INFO,
                    "instructions": "Use triage_incident on raw logs. Plans are never executed by this server; "
                                    "a human approves them in the web UI.",
                })
            if method == "ping":
                return _ok(mid, {})
            if method == "tools/list":
                return _ok(mid, {"tools": TOOLS})
            if method == "tools/call":
                return _ok(mid, self._call(params.get("name"), params.get("arguments") or {}))
            return _err(mid, -32601, f"method not found: {method}")
        except _BadParams as e:
            return _err(mid, -32602, str(e))

    def _call(self, name: str | None, args: dict[str, Any]) -> dict[str, Any]:
        if name == "triage_incident":
            logs = args.get("logs")
            if not isinstance(logs, str) or not logs.strip():
                raise _BadParams("logs must be a non-empty string")
            if not self.allow():
                return _tool_error("rate limit: try again in a minute")
            iid, dup = self.orch.start(logs)
            inc = self.orch.store.get_incident(iid) if dup else self.orch.run(iid)
            data = {**summarize(inc, self.base_url()), "deduplicated": dup}
            return _tool_result(data, is_error=inc["status"] == "failed")
        if name == "search_runbooks":
            q = args.get("query")
            if not isinstance(q, str) or not q.strip():
                raise _BadParams("query must be a non-empty string")
            k = max(1, min(int(args.get("k") or 3), 5))
            hits = self.orch.runbooks.search(q, k=k)
            return _tool_result({"results": [{"id": d.id, "title": d.title, "score": round(s, 3), "text": d.text[:1200]} for d, s in hits]})
        if name == "get_incident":
            inc = self.orch.store.get_incident(str(args.get("id", "")))
            if inc is None:
                return _tool_error("no such incident on this server instance")
            return _tool_result(summarize(inc, self.base_url()))
        if name == "list_actions":
            return _tool_result({n: {"risk": s.risk, "params": s.params, "description": s.description} for n, s in ACTION_CATALOG.items()})
        raise _BadParams(f"unknown tool: {name}")


class _BadParams(Exception):
    pass


def _ok(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _err(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def _tool_result(data: dict[str, Any], is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(data, indent=2)}], "structuredContent": data, "isError": is_error}


def _tool_error(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": True}
