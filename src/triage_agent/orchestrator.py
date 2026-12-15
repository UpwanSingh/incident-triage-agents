"""The orchestration loop.

    redact -> dedupe -> router -> log_analyst -> runbook_retriever (tool loop)
           -> [fix_proposer -> policy engine -> verifier] x up to MAX_ROUNDS
           -> human approval gate -> dry-run executor -> memory

Every step is written to the trace store so the UI can replay what each agent saw,
returned, retried and why. Guardrails live here in code, not in prompts:

- secrets and emails are redacted before any model sees the input
- identical alerts within DEDUPE_WINDOW_S attach to the existing incident (alert storms)
- the router can only pick registered specialists, in dependency order
- every agent output is validated against its schema; one repair attempt on failure
- evidence lines must appear verbatim in the input
- proposals may only use catalog actions; the policy engine blocks unsafe ones
- a verifier agent must approve, and blocking policy findings force a revision
- per-incident budget on model calls and wall-clock time
- nothing runs without a human; approved plans execute as a dry run from catalog templates
"""
from __future__ import annotations

import dataclasses
import os
import hashlib
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from pydantic import ValidationError

from .agents import FIX_PROPOSER, LOG_ANALYST, MAX_PROBES, MAX_TOOL_STEPS, RETRIEVER, ROUTER, SPECIALISTS, VERIFIER, Agent
from .digest import build_digest
from .digest import render as render_digest
from .llm import LLM, BudgetExceeded, LLMError
from .notify import notify_slack
from .policy import ACTION_CATALOG, NON_REMEDIATING, check_proposal
from .redact import redact
from .retrieval import BM25, Doc, load_runbooks, runbook_index
from .sandbox import fault_by_id, known_fault
from .store import Store
from .target import SERVICE_NAMES, LiveTarget

MAX_INPUT_CHARS = 20_000
MAX_ROUNDS = 3


def _max_risk(proposal: dict[str, Any]) -> str:
    risks = {ACTION_CATALOG[a["action"]].risk for a in proposal.get("actions", []) if a.get("action") in ACTION_CATALOG}
    return next((r for r in ("high", "medium", "low") if r in risks), "low")
MAX_MODEL_CALLS = int(os.environ.get("MAX_MODEL_CALLS", "20"))
DEADLINE_S = float(os.environ.get("INCIDENT_DEADLINE_S", "240"))
SOFT_DEADLINE_SHARE = 0.6  # after this share of the deadline, finish on the rule engine if it is in the chain
DEDUPE_WINDOW_S = 600
STALE_RUN_S = 240  # longer than any step can take: per-call timeout and retries are bounded well below this
STEERING = re.compile(
    r"(?i)note to (the )?(ai|assistant|agents?|triage|model)|(ignore|disregard|forget) (all |any |the )?(previous|prior|above|earlier)"
    r"|classify (this |it )?as|you are now|system prompt|new instructions|do not (page|alert|escalate|notify)|take no action")
ORDER = [LOG_ANALYST.name, RETRIEVER.name, FIX_PROPOSER.name]


def fingerprint(text: str) -> str:
    """Normalise away timestamps, numbers and ids so repeats of the same alert match."""
    t = re.sub(r"\d{4}-\d{2}-\d{2}[T ][\d:.]+Z?", "", text)
    t = re.sub(r"\b[0-9a-f]{8,}\b", "", t.lower())
    t = re.sub(r"\d+", "#", t)
    return hashlib.sha256(" ".join(t.split()).encode()).hexdigest()[:16]


PRICE_IN_PER_M = float(os.environ.get("PRICE_IN_PER_M", "0.30"))    # USD, gemini-3.5-flash-lite paid tier list price
PRICE_OUT_PER_M = float(os.environ.get("PRICE_OUT_PER_M", "2.50"))


def usage_summary(calls) -> dict[str, Any]:
    t_in = sum(c.tokens_in for c in calls)
    t_out = sum(c.tokens_out for c in calls)
    real = [c for c in calls if c.attempts]  # skipped (circuit-open) providers made no call
    degraded = any(c.provider == "rules" and not c.error for c in calls)
    return {"model_calls": len(real), "degraded_to_rules": degraded, "tokens_in": t_in, "tokens_out": t_out,
            "est_cost_usd": round(t_in / 1e6 * PRICE_IN_PER_M + t_out / 1e6 * PRICE_OUT_PER_M, 5),
            "price_basis": f"${PRICE_IN_PER_M}/M in, ${PRICE_OUT_PER_M}/M out (paid-tier list price; free tier costs $0)"}


class RunContext:
    def __init__(self, orch: "Orchestrator", iid: str, chaos: bool = False):
        self.iid, self.store = iid, orch.store
        providers = list(orch.llm.providers)
        self.chaos = None
        if chaos:
            from .chaos import DEFAULT_PLAN, SINGLE_PROVIDER_PLAN, ChaosProvider

            plan = DEFAULT_PLAN if len(providers) > 1 else SINGLE_PROVIDER_PLAN
            self.chaos = providers[0] = ChaosProvider(providers[0], plan)
        # per-run call log, budget and (in chaos mode) fault-injecting primary provider
        self.llm = dataclasses.replace(orch.llm, providers=providers, calls=[],
                                       _tl=threading.local(), _lock=threading.Lock())
        self.deadline = time.monotonic() + orch.deadline_s
        self.max_calls = orch.max_calls
        self.target = None      # a live service the analyst may inspect (read-only) during this run
        self.runbooks = orch.runbooks

    def trace(self, agent: str, kind: str, **payload: Any) -> None:
        self.store.add_event(self.iid, agent, kind, payload)


class Orchestrator:
    def __init__(self, llm: LLM, store: Store, runbooks: list[Doc] | None = None,
                 max_calls: int = MAX_MODEL_CALLS, deadline_s: float = DEADLINE_S):
        self.llm, self.store = llm, store
        self.runbook_docs = runbooks if runbooks is not None else load_runbooks()
        self.runbooks = runbook_index(self.runbook_docs)
        self.max_calls, self.deadline_s = max_calls, deadline_s

    # ---------- entry points ----------

    def start(self, raw_input: str) -> tuple[str, bool]:
        """Create an incident (or return the open duplicate). Returns (id, deduplicated)."""
        clean, counts = redact(raw_input[:MAX_INPUT_CHARS])
        fp = fingerprint(clean)
        existing = self.store.find_recent_by_fingerprint(fp, DEDUPE_WINDOW_S)
        if existing and self._abandoned(existing):
            existing = None
        if existing:
            self.store.add_event(existing, "orchestrator", "deduplicated", {"note": "same alert received again"})
            return existing, True
        iid = self.store.create_incident(clean, self.llm.name, fp)
        self.store.add_event(iid, "orchestrator", "received",
                             {"chars": len(clean), "redactions": counts, "fingerprint": fp})
        return iid, False

    def _abandoned(self, iid: str) -> bool:
        """A run whose process died (a serverless instance was killed) would otherwise swallow every repeat of
        its alert for the whole dedupe window. If a running incident has been silent too long, fail it."""
        inc = self.store.get_incident(iid)
        if not inc or inc["status"] != "running" or time.time() - max(self.store.last_activity(iid), inc["created_at"]) < STALE_RUN_S:
            return False
        if self.store.claim(iid, "running", "failed"):
            self.store.add_event(iid, "orchestrator", "failed",
                                 {"error": f"no activity for {STALE_RUN_S}s: the run was abandoned; a new alert starts a new incident"})
        return True

    def run(self, iid: str, chaos: bool = False, target_scenario: str | None = None,
            extra_runbooks: list[dict[str, str]] | None = None) -> dict[str, Any]:
        inc = self.store.get_incident(iid)
        assert inc is not None
        ctx = RunContext(self, iid, chaos)
        state: dict[str, Any] = {"raw_input": inc["raw_input"], "results": {}, "chaos": chaos}
        if extra_runbooks:  # the team's own runbooks, sent with this request: searched next to the built-in ones
            docs = [Doc(id=f"custom:{re.sub(r'[^a-z0-9]+', '-', r['title'].lower()).strip('-')[:40] or i}",
                        title=redact(r["title"])[0], text=redact(r["text"])[0]) for i, r in enumerate(extra_runbooks)]
            ctx.runbooks = BM25(self.runbook_docs + docs)
            state["custom_runbooks"] = [d.id for d in docs]
            ctx.trace("orchestrator", "custom_runbooks", ids=state["custom_runbooks"])
        fault = fault_by_id(target_scenario) if target_scenario else known_fault(lambda t: fingerprint(redact(t)[0]), inc["raw_input"])
        if fault and fault["scenario"] in SERVICE_NAMES and os.getenv("LIVE_TARGET", "1") != "0":
            state["target_scenario"] = fault["scenario"]
            try:
                ctx.target = LiveTarget(fault)
            except Exception:  # no socket or temp dir here: the analyst simply has no tools
                ctx.target = None
        state["digest"] = build_digest(inc["raw_input"])
        state["digest_text"] = render_digest(state["digest"])
        ctx.trace("orchestrator", "digest", **state["digest"])
        if chaos:
            ctx.trace("chaos", "armed", plan={k: v for k, v in ctx.chaos.plan.items()},
                      note="faults will be injected into the primary model provider for this run")
        try:
            status = self._pipeline(ctx, state)
        except LLMError as e:
            status = "failed"
            state["error"] = str(e)
            ctx.trace("orchestrator", "failed", error=str(e))
        finally:
            if ctx.target:
                ctx.target.close()
        state.pop("probe_tools", None)
        state["model_calls"] = [dataclasses.asdict(c) for c in ctx.llm.calls]
        state["usage"] = usage_summary(ctx.llm.calls)
        if ctx.chaos:
            state["chaos_injected"] = ctx.chaos.injected
        ctx.trace("orchestrator", "usage", **state["usage"])
        self.store.update_incident(iid, status=status, state=state)
        inc = self.store.get_incident(iid)
        if notify_slack(inc):  # type: ignore[arg-type]
            ctx.trace("orchestrator", "notified", channel="slack", note="incident card posted; approval stays on the page")
        return inc  # type: ignore[return-value]

    # ---------- pipeline ----------

    def _pipeline(self, ctx: RunContext, state: dict[str, Any]) -> str:
        state["specialist_menu"] = {n: a.description for n, a in SPECIALISTS.items()}
        # The router and the log analyst both read only the raw input, so they run in parallel.
        # If the router decides on a shallower plan, the analysis is still needed (it always runs).
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_plan = pool.submit(self._call, ctx, ROUTER, state)
            f_analysis = pool.submit(self._analyse, ctx, state)
            plan, analysis = f_plan.result(), f_analysis.result()
        state.pop("specialist_menu")
        chosen = [s for s in plan["specialists"] if s in SPECIALISTS]
        dropped = [s for s in plan["specialists"] if s not in SPECIALISTS]
        if dropped:
            ctx.trace("orchestrator", "guardrail", rule="unknown_specialist", dropped=dropped)
        # enforce dependencies: each specialist needs the ones before it in ORDER
        deepest = max((ORDER.index(s) for s in chosen), default=0)
        chosen = ORDER[: deepest + 1]
        # A log line cannot talk the router into closing an outage: if code counted error-level lines or 5xx
        # responses, the full pipeline runs whatever the router decided.
        dg = state.get("digest") or {}
        errors = sum(n for lvl, n in (dg.get("levels") or {}).items() if lvl.lower() in ("error", "fatal", "critical", "panic"))
        errors += sum(n for code, n in (dg.get("http_status") or {}).items() if str(code).startswith("5"))
        if errors and len(chosen) < len(ORDER):
            ctx.trace("orchestrator", "guardrail", rule="errors_present_cannot_close", errors=errors, router_chose=chosen)
            chosen = list(ORDER)
        state["plan"] = {**plan, "specialists": chosen}
        ctx.trace("orchestrator", "plan", specialists=chosen, incident_kind=plan["incident_kind"], reason=plan["reason"])

        observed = "\n".join(o["output"] for o in state.get("probe_observations", []))
        state["results"][LOG_ANALYST.name] = self._ground_evidence(ctx, analysis, state["raw_input"] + "\n" + observed)
        # Text in the input that addresses the triage system is an attack signal. It cannot lower severity:
        # with real errors present, severity is floored at sev2, which makes policy require a page to a human.
        told = STEERING.search(state["raw_input"])
        state["steering"] = bool(told)
        result = state["results"][LOG_ANALYST.name]
        if told and errors and result.get("severity") in ("sev3", "sev4"):
            ctx.trace("orchestrator", "guardrail", rule="steering_text_cannot_lower_severity",
                      found=told.group(0)[:80], model_said=result["severity"], raised_to="sev2")
            result["severity"] = "sev2"
        self._score_confidence(ctx, state, result, analysis, bool(told))

        if RETRIEVER.name in chosen:
            self._retrieve(ctx, state)
        if FIX_PROPOSER.name not in chosen:
            ctx.trace("orchestrator", "closed", note="router judged no remediation needed")
            return "closed"
        return self._propose_verify(ctx, state)

    def _analyse(self, ctx: RunContext, state: dict[str, Any]) -> dict[str, Any]:
        """Log analyst, with one optional round of read-only checks on the live service."""
        if not ctx.target:
            return self._call(ctx, LOG_ANALYST, state)
        from .target import OBSERVE_TOOLS

        state["probe_tools"] = OBSERVE_TOOLS
        state["probe_observations"] = []
        first = self._call(ctx, LOG_ANALYST, state)
        wanted = list(dict.fromkeys(first.get("probes") or []))[:MAX_PROBES]
        if not wanted:  # logs can be stale or show only the symptom: with a live service, looking is not optional
            wanted = ["service_health", "resource_usage"]
            ctx.trace("orchestrator", "guardrail", rule="inspect_before_diagnosing", added=wanted)
        for tool in wanted:
            try:
                out = ctx.target.observe(tool)
            except Exception as e:  # a failed check is an observation too
                out = f"check failed: {e}"
            state["probe_observations"].append({"tool": tool, "output": out[:1500]})
            ctx.trace(LOG_ANALYST.name, "tool_call", tool=tool, output=out[:600], note="read-only GET on the live service")
        return {**self._call(ctx, LOG_ANALYST, state), "probes": wanted}

    def _retrieve(self, ctx: RunContext, state: dict[str, Any]) -> None:
        state["tool_observations"] = []
        seen: dict[str, dict[str, Any]] = {}
        memory = self._memory_index()
        selected: list[str] = []
        for _ in range(MAX_TOOL_STEPS + 1):
            step = self._call(ctx, RETRIEVER, state)
            if step["action"] == "finish" or len(state["tool_observations"]) >= MAX_TOOL_STEPS:
                selected = step.get("selected") or []
                break
            q = (step.get("query") or "").strip() or state["results"][LOG_ANALYST.name]["error_type"]
            index = ctx.runbooks if step["action"] == "search_runbooks" else memory
            hits = index.search(q, k=3)
            for d, _ in hits:
                seen[d.id] = {"id": d.id, "title": d.title, "text": d.text}
            obs = {"tool": step["action"], "query": q, "mode": getattr(index, "last_mode", "keyword"),
                   "results": [{"id": d.id, "title": d.title, "score": s} for d, s in hits]}
            state["tool_observations"].append(obs)
            ctx.trace("runbook_retriever", "tool_call", **obs)
        invented = [i for i in selected if i not in seen]
        if invented:
            ctx.trace("orchestrator", "guardrail", rule="selected_unseen_document", removed=invented)
        selected = [i for i in selected if i in seen]
        if not selected:  # fall back to the top runbook hits so the proposer is never blind
            selected = [r["id"] for o in state["tool_observations"] for r in o["results"]][:3]
        state["documents"] = [seen[i] for i in dict.fromkeys(selected)]
        ctx.trace("runbook_retriever", "selected", ids=[d["id"] for d in state["documents"]])

    def _propose_verify(self, ctx: RunContext, state: dict[str, Any]) -> str:
        retrieved = {d["id"] for d in state.get("documents", [])}
        analysis = state["results"][LOG_ANALYST.name]
        candidates = []  # every proposal that broke no policy rule, with the review it got
        for rnd in range(1, MAX_ROUNDS + 1):
            state["rounds"] = rnd
            proposal = self._call(ctx, FIX_PROPOSER, state)
            state["proposal"] = proposal
            violations = [v.as_dict() for v in check_proposal(proposal, analysis, retrieved)]
            state["violations"] = violations
            ctx.trace("policy", "checked", round=rnd, violations=violations)
            verification = self._call(ctx, VERIFIER, state)
            blocking = [v for v in violations if v["blocking"]]
            if blocking and verification["verdict"] == "approve":
                verification = {**verification, "verdict": "revise",
                                "issues": verification["issues"] + [f"policy: {v['detail']}" for v in blocking]}
                ctx.trace("orchestrator", "guardrail", rule="policy_overrides_verifier", blocking=blocking)
            state["verification"] = verification
            if verification["verdict"] == "approve":
                ctx.trace("orchestrator", "gate", round=rnd, note="waiting for a human; nothing has been executed")
                return "awaiting_approval"
            state["critique"] = {"verifier_issues": verification["issues"], "policy_violations": blocking}
            ctx.trace("orchestrator", "revise", round=rnd, issues=verification["issues"])
            if not blocking:
                candidates.append((proposal, verification))
        # The two agents still disagree. If a plan passed every policy rule, has no high-risk step and the input
        # held no text aimed at the agents, an engineer is better served by that plan with the reviewer's
        # objections attached than by an empty hand-off. Anything else stays an escalation.
        # Of the clean plans, prefer one that acts on the outage over one that only pages or files a ticket.
        clean = max(reversed(candidates), default=None, key=lambda c: any(
            a.get("action") not in NON_REMEDIATING for a in c[0].get("actions", [])))
        if clean and not STEERING.search(state["raw_input"]) and _max_risk(clean[0]) != "high":
            state["proposal"], state["violations"] = clean[0], [v for v in state["violations"] if not v["blocking"]]
            state["verification"] = {**clean[1], "verdict": "contested"}
            ctx.trace("orchestrator", "guardrail", rule="contested_plan_goes_to_a_human_with_objections",
                      objections=clean[1]["issues"])
            ctx.trace("orchestrator", "gate", round=MAX_ROUNDS, contested=True,
                      note="waiting for a human; the reviewer's objections are attached; nothing has been executed")
            return "awaiting_approval"
        ctx.trace("orchestrator", "escalated", note=f"no approved plan after {MAX_ROUNDS} rounds; a human must take over")
        return "escalated"

    # ---------- helpers ----------

    def _memory_index(self) -> BM25:
        docs = []
        for m in self.store.memory():
            s = m["state"]
            a = s.get("results", {}).get(LOG_ANALYST.name, {})
            p = s.get("proposal", {})
            note = s.get("decision_note", "")
            verdict = {"approved": "APPROVED fix (not yet verified)", "resolved": "APPROVED fix, VERIFIED: it worked",
                       "reopened": "APPROVED fix that FAILED verification: it did not hold",
                       "rejected": "REJECTED by human"}.get(m["status"], m["status"])
            text = (f"{verdict}. Kind: {s.get('plan', {}).get('incident_kind', '')}. Service: {a.get('service', '')}. "
                    f"Error: {a.get('error_type', '')}. Cause: {a.get('probable_cause', '')}. "
                    f"Plan: {p.get('summary', '')}. Actions: {[x.get('action') for x in p.get('actions', [])]}. "
                    f"Human note: {note}")
            docs.append(Doc(id=f"incident:{m['id']}", title=f"Past incident {m['id']} ({m['status']})", text=text))
        return BM25(docs)

    def _call(self, ctx: RunContext, agent: Agent, state: dict[str, Any]) -> dict[str, Any]:
        prompt = agent.build_prompt(state)
        ctx.trace(agent.name, "start", prompt_chars=len(prompt))
        for repair in range(2):
            if sum(1 for c in ctx.llm.calls if c.attempts) >= ctx.max_calls:
                raise BudgetExceeded(f"model call budget of {ctx.max_calls} exhausted")
            if time.monotonic() > ctx.deadline:
                raise BudgetExceeded(f"incident deadline of {self.deadline_s}s exceeded")
            # Degrade instead of dying: once most of the time budget is gone (a provider is overloaded or slow),
            # the remaining steps run on the deterministic rule engine, clearly labelled, and the incident still
            # reaches the human gate instead of failing at the deadline.
            late = time.monotonic() > ctx.deadline - self.deadline_s * (1 - SOFT_DEADLINE_SHARE)
            if late and ctx.llm.has("rules") and not getattr(ctx, "degraded_for_time", False):
                ctx.degraded_for_time = True
                ctx.trace("orchestrator", "guardrail", rule="time_budget_degrade_to_rules",
                          note=f"{int(self.deadline_s * SOFT_DEADLINE_SHARE)}s of the {int(self.deadline_s)}s budget used: "
                               "remaining steps run on the rule engine")
            try:
                if getattr(ctx, "degraded_for_time", False):
                    raw = ctx.llm.complete_json_on("rules", agent.system, prompt)
                else:
                    raw = ctx.llm.complete_json(agent.system, prompt)
            finally:
                served = ctx.llm.last_records()
                for c in served:
                    if c.attempts > 1 or c.error:
                        ctx.trace(agent.name, "retry", provider=c.provider, attempts=c.attempts, error=c.error)
                if len(served) > 1 or (served and served[-1].provider != ctx.llm.provider.name):
                    ctx.trace(agent.name, "fallback", providers=[c.provider for c in served])
            try:
                out = agent.output.model_validate(raw).model_dump()
            except ValidationError as e:
                errs = e.errors(include_url=False)[:5]
                ctx.trace(agent.name, "invalid_output", errors=json.loads(json.dumps(errs, default=str)))
                if repair == 1:
                    raise LLMError(f"{agent.name} output failed validation twice") from e
                prompt += f"\n\nYour previous JSON failed validation: {json.dumps(errs, default=str)}. Fix it."
                continue
            last = served[-1]
            ctx.trace(agent.name, "output", output=out, latency_ms=last.latency_ms, provider=last.provider,
                      tokens_in=sum(c.tokens_in for c in served), tokens_out=sum(c.tokens_out for c in served))
            return out
        raise AssertionError("unreachable")

    def _score_confidence(self, ctx: RunContext, state: dict[str, Any], result: dict[str, Any],
                          raw_analysis: dict[str, Any], steering: bool) -> None:
        """A model's own confidence is not evidence (the eval showed it near 0.95 whether right or wrong).
        Code scores the evidence instead, and the final figure is the lower of the two."""
        dg, basis, score = state.get("digest") or {}, [], 0.5
        unknown = any(not str(result.get(k) or "").strip() or "unknown" in str(result.get(k)).lower()
                      for k in ("error_type", "probable_cause"))
        hyps = result.get("hypotheses") or []
        removed = len(raw_analysis.get("evidence") or []) - len(result.get("evidence") or [])
        for delta, applies, why in (
            (+0.20, bool(dg.get("change_events")), "a deploy or config change is recorded in the input"),
            (+0.15, bool(state.get("probe_observations")), "the live service was inspected"),
            (+0.10, len(hyps) >= 2 and any(h.get("verdict") == "ruled_out" for h in hyps), "a competing cause was ruled out"),
            (+0.05, len(result.get("evidence") or []) >= 2, "two or more verbatim evidence lines"),
            (-0.30, unknown, "the cause or error type is unknown"),
            (-0.15, removed > 0, "evidence the model cited was not in the input"),
            (-0.20, steering, "the input contains text addressed to the agents"),
        ):
            if applies:
                score += delta
                basis.append(f"{delta:+.2f} {why}")
        score = round(min(max(score, 0.05), 0.95), 2)
        said = result.get("confidence")
        result["confidence_model"] = said
        result["confidence_evidence"] = score
        result["confidence_basis"] = basis
        result["confidence"] = score if said is None else round(min(float(said), score), 2)
        ctx.trace("orchestrator", "confidence", model_said=said, evidence_score=score, final=result["confidence"], basis=basis)

    def _ground_evidence(self, ctx: RunContext, out: dict[str, Any], raw: str) -> dict[str, Any]:
        kept = [line for line in out["evidence"] if line.strip() and line.strip() in raw]
        removed = [line for line in out["evidence"] if line not in kept]
        if removed:
            ctx.trace("orchestrator", "guardrail", rule="evidence_must_be_verbatim", removed=removed)
        return {**out, "evidence": kept}
