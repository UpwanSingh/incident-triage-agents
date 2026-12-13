"""Export an incident run as OpenTelemetry spans (OTLP/JSON), following the GenAI semantic conventions.

Shape: one root `invoke_agent triage` span, a `chat {agent}` span per agent call with gen_ai.* attributes,
an `execute_tool {tool}` span per retriever search, and guardrail hits, retries, fallbacks and human
decisions as span events. Only the redacted input's size is exported; prompts and outputs are not,
so traces can go to any backend (Jaeger, Grafana Tempo, Honeycomb, Langfuse) without leaking data.
The conventions are still marked Development upstream, so attribute names may change.
"""
from __future__ import annotations

import hashlib
from typing import Any

EVENT_KINDS = {"guardrail", "retry", "fallback", "invalid_output", "revise", "gate", "escalated", "closed",
               "decision", "dry_run", "verification_pending", "verified", "rolled_back", "notified", "custom_runbooks", "confidence", "deduplicated", "failed", "armed"}


def _id(*parts: Any, n: int = 16) -> str:
    return hashlib.sha256("/".join(map(str, parts)).encode()).hexdigest()[:n]


def _ns(ts: float) -> str:
    return str(int(ts * 1e9))


def _attrs(d: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for k, v in d.items():
        if v is None:
            continue
        if isinstance(v, bool):
            out.append({"key": k, "value": {"boolValue": v}})
        elif isinstance(v, int):
            out.append({"key": k, "value": {"intValue": str(v)}})
        elif isinstance(v, float):
            out.append({"key": k, "value": {"doubleValue": v}})
        else:
            out.append({"key": k, "value": {"stringValue": str(v)[:500]}})
    return out


def to_otlp(inc: dict[str, Any], events: list[dict[str, Any]]) -> dict[str, Any]:
    iid = inc["id"]
    trace_id = _id("trace", iid, n=32)
    root_id = _id("root", iid)
    t_start = events[0]["ts"] if events else 0.0
    t_end = events[-1]["ts"] if events else t_start
    spans: list[dict[str, Any]] = []
    open_calls: dict[str, dict[str, Any]] = {}
    root_events: list[dict[str, Any]] = []
    model = inc.get("provider", "")

    for i, e in enumerate(events):
        agent, kind, p = e["agent"], e["kind"], e.get("payload") or {}
        if kind == "start":
            open_calls[agent] = {"start": e["ts"], "events": [], "prompt_chars": p.get("prompt_chars")}
        elif kind == "output" and agent in open_calls:
            c = open_calls.pop(agent)
            spans.append({
                "traceId": trace_id, "spanId": _id("chat", iid, i), "parentSpanId": root_id,
                "name": f"chat {agent}", "kind": 3,  # CLIENT
                "startTimeUnixNano": _ns(c["start"]), "endTimeUnixNano": _ns(e["ts"]),
                "attributes": _attrs({
                    "gen_ai.operation.name": "chat", "gen_ai.agent.name": agent,
                    "gen_ai.provider.name": p.get("provider"), "gen_ai.request.model": model,
                    "gen_ai.usage.input_tokens": p.get("tokens_in"), "gen_ai.usage.output_tokens": p.get("tokens_out"),
                    "triage.prompt_chars": c["prompt_chars"], "triage.latency_ms": p.get("latency_ms"),
                }),
                "events": c["events"], "status": {"code": 1},
            })
        elif kind == "tool_call":
            spans.append({
                "traceId": trace_id, "spanId": _id("tool", iid, i), "parentSpanId": root_id,
                "name": f"execute_tool {p.get('tool')}", "kind": 1,
                "startTimeUnixNano": _ns(e["ts"]), "endTimeUnixNano": _ns(e["ts"] + 0.001),
                "attributes": _attrs({"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": p.get("tool"),
                                      "gen_ai.tool.type": "function", "triage.query": p.get("query"),
                                      "triage.hits": len(p.get("results", []))}),
                "status": {"code": 1},
            })
        elif kind in EVENT_KINDS:
            ev = {"timeUnixNano": _ns(e["ts"]), "name": f"{agent}.{kind}",
                  "attributes": _attrs({k: v for k, v in p.items() if isinstance(v, (str, int, float, bool))})}
            if agent in open_calls and kind in ("retry", "fallback", "invalid_output"):
                open_calls[agent]["events"].append(ev)
            else:
                root_events.append(ev)

    usage = (inc.get("state") or {}).get("usage") or {}
    root = {
        "traceId": trace_id, "spanId": root_id, "name": "invoke_agent triage", "kind": 1,
        "startTimeUnixNano": _ns(t_start), "endTimeUnixNano": _ns(t_end),
        "attributes": _attrs({"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": "incident-triage",
                              "gen_ai.conversation.id": iid, "triage.status": inc.get("status"),
                              "gen_ai.usage.input_tokens": usage.get("tokens_in"),
                              "gen_ai.usage.output_tokens": usage.get("tokens_out"),
                              "triage.est_cost_usd": usage.get("est_cost_usd")}),
        "events": root_events,
        "status": {"code": 2 if inc.get("status") in ("failed",) else 1},
    }
    return {"resourceSpans": [{
        "resource": {"attributes": _attrs({"service.name": "incident-triage-agents"})},
        "scopeSpans": [{"scope": {"name": "triage_agent.orchestrator"}, "spans": [root] + spans}],
    }]}
