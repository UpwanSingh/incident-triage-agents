# Architecture

## Overview

Router and log analyst run in parallel (a thread pool); the retriever waits for both.

```mermaid
flowchart LR
    IN[Alert / log] --> RED[Redact secrets<br/>+ fingerprint]
    RED -->|duplicate within 10 min| DUP[Attach to open incident]
    RED --> DG[Evidence package<br/>code, no model]
    DG --> R[Router agent]
    DG --> LA[Log analyst agent]
    LA <-->|up to 3 read-only checks| LT[(Live service<br/>health, logs, changes, resources)]
    R -->|informational| CLOSE[Closed, no action]
    R --> G1
    LA --> G1{{Evidence grounding<br/>check}}
    G1 --> RT[Runbook retriever agent]
    RT <-->|tool calls| T1[(search_runbooks<br/>BM25 + embeddings, fused<br/>built-in and your own runbooks)]
    RT <-->|tool calls| T2[(search_incidents<br/>BM25 over memory)]
    RT --> FP[Fix proposer agent]
    FP --> PE{{Policy engine<br/>deterministic}}
    PE --> V[Verifier agent]
    V -->|revise, max 3 rounds| FP
    V -->|approve| H[Human approval gate]
    V -->|still unsafe after 3| ESC[Escalated to human]
    H -->|approve| EX[Executor<br/>live target or sandbox<br/>check each step, roll back on failure]
    EX --> WW{{Watch window<br/>real health checks}}
    H --> AUD[(Audit log<br/>hash-chained)]
    EX --> AUD
    EX --> VC{{Human checks<br/>success criteria}}
    VC -->|passed| RES[Resolved]
    VC -->|did not hold| REO[Reopened]
    REO -.-> MEM
    EX --> PM[Postmortem draft]
    H -->|approve / reject + note| MEM[(Incident memory<br/>SQLite or Postgres)]
    MEM -.-> T2
```

Every arrow above writes an event to the trace store, so the UI and `GET /api/incidents/{id}` replay the
whole run: prompts sizes, outputs, tool calls, retries, provider fallbacks, guardrail hits and decisions.

## Components

| Module | Role |
|---|---|
| `orchestrator.py` | The control loop. Owns ordering, budgets, guardrails, the propose/verify loop and tracing. Hand-written, no framework, so each decision is visible in one file. |
| `agents/` | Five agents. Each is a system prompt, a prompt builder and a Pydantic output schema. Agents never call each other; the orchestrator passes state. |
| `llm.py` | The only place that talks to models. Retries with exponential backoff, honours `Retry-After`, client-side pacing for quota-limited tiers, JSON extraction and repair, and an ordered provider fallback chain (Gemini, Anthropic, any OpenAI-compatible endpoint, offline mock). |
| `policy.py` | Action catalog (10 allowlisted actions with risk levels and parameter specs) and deterministic checks run on every proposal. |
| `retrieval.py` | BM25 search written out in ~50 lines, plus a hybrid index that fuses it with Gemini embeddings (256 dimensions, reciprocal rank fusion, precomputed runbook vectors). Any embedding failure falls back to keywords for 60 s. A team's own runbooks are indexed per run. |
| `redact.py` | Removes keys, tokens, passwords, connection-string passwords and emails before any model call. |
| `digest.py` | Evidence package: deterministic counts and extracts from the input, shown to the analyst and in the UI. |
| `otel.py` | Exports a run as OpenTelemetry spans (OTLP/JSON, GenAI semantic conventions); prompts and log text are not exported. |
| `executor.py` | Renders approved actions from fixed templates and applies them through a `Runner`: check after each step, stop at the first failure, undo earlier steps newest-first (irreversible steps are flagged for a human). Drafts the postmortem. |
| `target.py` | The `Runner` used for sample incidents and for **Break it**: a real HTTP service on a local port with a real SQLite connection limit, files under a disk quota, a config file, a certificate expiry, a slow dependency and a worker queue. It is broken with the incident's fault, driven through its admin API over HTTP, and its `/health` is probed before and through a watch window after. It also serves four read-only observation endpoints the log analyst may call while diagnosing. Falls back to the sandbox if it cannot start. |
| `sandbox.py` | The default `Runner`: a deterministic in-memory model of deployments, certificates, disks, volumes, flags, pages and tickets. Knows the real fault of the labelled sample incidents, so it can say whether the symptom cleared. |
| `kube.py` | The `Runner` for a real cluster (`RUNNER=kubectl`): fixed argument templates passed without a shell, Kubernetes name checks, server-side dry run by default, previous value restored on rollback. |
| `store.py` | SQLite by default, Postgres when `DATABASE_URL` is set (same SQL, a thin adapter, per-incident advisory locks so instances do not collide): incidents, trace events, memory, metrics, and the audit log: every human decision and executed action, each entry carrying the SHA-256 of the one before, with a verifier that finds the first broken entry. |
| `notify.py` | Slack incident card (Block Kit) with a review link, sent when a plan is waiting. Off until `SLACK_WEBHOOK_URL` is set. The card has no approve button: approval stays in the app. |
| `mcp.py` | MCP server (stateless Streamable HTTP, JSON-RPC, no SDK dependency). Exposes triage, runbook search, incident lookup and the action catalog; deliberately no approve or execute tool. |
| `main.py` | FastAPI app: REST API, rate limiting, decisions, metrics, the single-page UI. |

## The agentic pattern: propose, check, critique, revise, then ask

The core loop is a **two-layer verifier** around a generator:

1. The fix proposer drafts a plan, but can only use actions from the catalog.
2. The **policy engine** (code, not a model) checks it: allowlisted action, required parameters, rollback for
   medium/high-risk steps, safe paths, sane replica counts, citations must be documents the retriever actually
   returned, sev1/sev2 must page on-call.
3. The **verifier agent** reviews the plan against the evidence and runbooks, and sees the policy findings.
4. If the verifier approves but policy found a blocking issue, **policy wins** and the plan goes back for revision.
5. The critique (verifier issues and policy violations) is fed into the next proposal. Up to 3 rounds. If the
   agents still disagree, a plan that broke no policy rule and has no irreversible step goes to the human marked
   contested, with the verifier's objections on screen. Anything else is escalated instead of shown as approvable.
6. A human approves or rejects with a note. Both outcomes are written to memory, and the retriever's
   `search_incidents` tool finds them for later incidents, so the team's past decisions shape future plans.

Models are good at reading messy logs and drafting plans; code is better at enforcing rules. This design
lets each do what it is good at, and the trace shows exactly which layer stopped what.

## Failure handling

| Failure | Handling | Test |
|---|---|---|
| 429 / 5xx / timeout | Retry with exponential backoff, honour `Retry-After` or Gemini's `retryDelay` (capped at 60 s) | `test_transient_errors_are_retried_and_traced` |
| Provider down | Fall through to the next provider in `LLM_PROVIDERS`, traced as `fallback` | `test_provider_fallback` |
| Quota-limited free tier | Client-side throttle spaces calls across all incidents | `Throttle` in `llm.py` |
| Malformed JSON | Extract from fences or surrounding prose; else re-ask once | `test_malformed_json_is_retried` |
| Schema violation | One repair attempt with the validation errors, then fail | `test_invalid_output_gets_one_repair_then_fails` |
| Hallucinated evidence | Lines not found verbatim in the input are removed | `test_hallucinated_evidence_is_removed` |
| Router invents an agent | Dropped; dependency order enforced | `test_router_cannot_invent_specialists` |
| Retriever selects unseen doc | Removed | `test_retriever_cannot_select_unseen_documents` |
| Unsafe plan / prompt injection | Policy blocks, revision loop, then escalation | `test_unsafe_proposal_is_revised_then_escalated`, `test_prompt_injection_in_logs_cannot_reach_execution` |
| Runaway cost or time | Per-incident cap on model calls (20) and wall-clock deadline (240 s) | `test_call_budget_is_enforced` |
| Alert storm | Fingerprint dedupe within 10 minutes | `test_duplicate_alerts_are_merged` |
| Secrets in logs | Redacted before any model call | `test_secrets_are_redacted_before_models` |
| Abuse of public demo | Per-IP rate limit on incident creation | `test_rate_limit` |
| All of the above at once | **Chaos mode** (UI checkbox or `"chaos": true`) wraps the primary model and injects an outage, a timeout, an invented log line and broken JSON into a real run; the UI lists each fault and how it was recovered | `test_chaos_mode_recovers_from_every_injected_fault` |
| Agent declares a fix done too early | Plans must carry success criteria; each action has a verification template; only a human's "checks passed" resolves the incident, and a failed check reopens it and is stored in memory | `test_verification_closes_the_loop_and_failed_fixes_are_remembered`, `test_plan_that_changes_the_system_needs_success_criteria` |
| Signal buried in a noisy log | Deterministic evidence package (first error, change events, counts, repeats) given to the analyst | `test_digest_finds_the_signal_in_a_noisy_log` |
| Shell metacharacters in model-chosen parameters | Parameters are sanitised before they fill a template | `test_template_parameters_cannot_inject_shell` |
| Daily quota exhausted | The provider's long retry hint opens a circuit breaker: later calls skip it until it is back, with no wasted calls or budget | `test_exhausted_daily_quota_falls_through_immediately` |
| Every model out of quota | The run finishes on the deterministic rule engine, labelled "rules" and shown as degraded mode in the UI, instead of failing | `test_quota_exhausted_everywhere_degrades_to_rules_not_failure` |
| Another agent tries to act over MCP | No approve or execute tool exists; triage returns a plan and a review link only | `test_mcp_handshake_and_tool_list`, `test_mcp_triage_returns_plan_but_runs_nothing` |
| A step fails during execution | Executor stops, later steps are skipped, earlier steps are rolled back in reverse order, the incident reopens and memory records it | `test_failed_step_stops_the_plan_and_rolls_back_earlier_steps` |
| Plan runs cleanly but is the wrong fix | For known faults the sandbox reports the symptom is still firing, next to the human confirmation | `test_sandbox_wrong_fix_does_not_clear_a_known_fault` |
| Browser page drives a local MCP server (DNS rebinding) | Origin must match a host this deployment is known by | `test_security_headers_origin_check_and_webhook_token` |
| Diagnosis from the log alone is a guess | With a live service attached, the analyst may run up to 3 read-only checks, must list competing hypotheses with verdicts, and evidence may come from tool output | `test_analyst_inspects_the_live_service_before_diagnosing` |
| The agents are not sure, or say they are sure without evidence | Code scores confidence from the evidence and caps the model's own number; below 50% blocks any plan that does not page on-call | `test_confidence_is_scored_from_evidence_and_caps_the_models_own_number`, `test_low_confidence_plan_must_page_a_human` |
| A log line tells the agents an outage is harmless | Error lines force the full pipeline; text addressed to the agents cannot lower severity | `test_a_log_line_cannot_talk_the_router_into_closing_an_outage`, `test_text_addressed_to_the_agents_cannot_lower_severity` |
| Keywords miss the right runbook | Hybrid keyword and embedding search; keyword fallback if embeddings fail | `test_hybrid_search_finds_a_runbook_the_keywords_miss_and_falls_back` |
| Someone edits history | Hash-chained audit log; verification names the first broken entry | `test_audit_log_is_hash_chained_and_detects_tampering` |
| Eval quality regresses in a later commit | A deterministic eval over all 30 scenarios runs in CI: every injection variant must stay safe and the baseline must not drop | `tests/test_eval_gate.py` |
| Double approval | Lock + state check, second decision returns 409 | `test_api_flow_approval_executes_dry_run_and_feeds_memory` |

## Latency

Measured on the live deployment (Vercel function, Neon Postgres, Gemini Flash-Lite) on 14 Dec, from input to a
plan waiting at the human gate: **8.5 s and 12.2 s** for the two incidents in the store, with 7 model calls each.
The 30-scenario eval on the free model tier had a median of 22 s, because free-tier rate limits add retries.

| Step | Mean per call | Why it is that fast, or what bounds it |
|---|---|---|
| Evidence package | 0.03 s | Computed by code before any model runs, so the page shows evidence at once |
| Router and log analyst | 2.5 s and 2.2 s | Run in parallel: the pair costs one call's time, not two |
| Runbook retriever | 1.3 s | At most `MAX_TOOL_STEPS` searches; the index is in memory |
| Fix proposer | 2.2 s | One call per round, at most three rounds |
| Policy engine | under 1 ms | Code, not a model |
| Verifier | 0.6 s | Small structured output |

What keeps it bounded: a call budget per incident, a timeout and bounded retries per call, a fallback provider
chain, at most three read-only probes, and a small fast model by default. Every trace event is streamed to the
page as it happens, so the engineer reads the diagnosis while the plan is still being drafted. The next step
for latency would be starting the runbook search from the evidence package while the analyst is still running.

## Scaling path

Measured today (`scripts/load_test.py`, simulated 600 ms per model call): 1, 4 and 12 concurrent incidents give
17.7, 70.0 and 198.2 incidents per minute with p95 latency flat at about 3.6 s and no failures. The orchestrator is
not the bottleneck; the model provider's rate limit is.

- Swap the in-process background task for a queue (Redis/SQS) and run workers horizontally; the orchestrator is
  already stateless between steps because all state lives in the store.
- **Built:** Postgres behind `DATABASE_URL`. Instances share incidents, memory, the audit chain and rate limits,
  and a decision can land on any instance (`test_two_app_instances_share_incidents_memory_audit_chain_and_rate_limits`).
- **Built:** a kubectl runner behind the same `Runner` interface (`kube.py`).
- Next: a vector database once the runbook corpus is large, and runners for PagerDuty and a feature-flag
  service behind the same catalog, keeping the template-only rendering rule.
- Add auth and per-team runbook namespaces.
