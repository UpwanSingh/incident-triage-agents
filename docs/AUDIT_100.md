# Audit: 100 improvement areas, ranked

A full pass over the entry on 10 December 2026, against the hackathon rubric: architecture 35%, innovation 25%,
real-world utility 25%, demo clarity 15%. Items are ranked by expected effect on the score for the effort.

- **Impact:** H, M or L. **Effort:** S (under an hour), M (hours), L (days).
- **Status:** *Shipped* (in this pass), *Had it* (already in the entry, checked again), *Next* (worth doing before
  the deadline), *Later* (real, but past the point of return for a hackathon), *No* (considered and rejected, with
  the reason).

Tools used for the audit: the `security-review` skill over the diff, the test suite and CI, the real-model eval,
the load test, and a read of the rubric, resources page and recent winning incident agents on Devpost.

## Top 10

| # | Area | Improvement | Impact | Effort | Status |
|---|---|---|---|---|---|
| 1 | Utility | Approved plans only produced a dry-run printout. Now they **run step by step in a sandbox simulation** behind a `Runner` interface, with a check after every step | H | M | Shipped |
| 2 | Architecture | **Stop and roll back**: a failed step halts the plan and undoes earlier steps newest-first; irreversible steps are flagged for a human | H | M | Shipped |
| 3 | Utility | **Closed loop on known faults**: for the labelled sample incidents the sandbox knows the fault, so it reports whether the original error cleared. The wrong fix does not clear it | H | M | Shipped |
| 4 | Eval | Outcome metric in the eval: plan executed cleanly, and symptom cleared, per run | H | S | Shipped |
| 5 | Reliability | Live demo could fail in judging week when the free quota ran out. Circuit breaker plus degradation to the rule engine | H | M | Shipped |
| 6 | Innovation | MCP server so other agents can use the team as a tool, with no approve tool | H | M | Shipped |
| 7 | Security | MCP `Origin` validation that also resists DNS rebinding, request size cap, security headers and CSP, optional webhook bearer token | M | S | Shipped |
| 8 | Demo | Judge path on the page now covers the sandbox, the rollback and the MCP command | M | S | Shipped |
| 9 | Demo | Re-recorded the video to show sandbox execution, rollback and MCP, with the current numbers | H | M | Shipped |
| 10 | Docs | Comparison with existing tools, load-test table, licence file | M | S | Shipped |

## Architecture and engineering (35%)

| # | Improvement | Impact | Effort | Status |
|---|---|---|---|---|
| 11 | Hand-written orchestrator in one file, no framework | H | – | Had it |
| 12 | Typed outputs (Pydantic) with one repair attempt | H | – | Had it |
| 13 | Parallel router and log analyst | M | – | Had it |
| 14 | Per-incident model-call budget and deadline | H | – | Had it |
| 15 | Provider chain with retries, backoff and server retry hints | H | – | Had it |
| 16 | Second Gemini model as automatic backup (quotas are per model) | M | S | Had it |
| 17 | Skipped providers no longer count against the call budget | M | S | Shipped |
| 18 | `Runner` protocol so a real executor drops in behind the sandbox | H | S | Shipped |
| 19 | Deterministic sandbox, so execution is reproducible and testable | M | S | Shipped |
| 20 | Stateless MCP transport that works on serverless | M | S | Shipped |
| 21 | HMAC-signed snapshots for cross-instance decisions | H | – | Had it |
| 22 | NDJSON streaming so serverless runs stay inside one request | M | – | Had it |
| 23 | Queue-backed workers (Redis or SQS) | M | L | Later |
| 24 | Postgres store for shared memory across instances | M | L | Later |
| 25 | Hybrid or vector retrieval for large runbook sets | L | M | Later: BM25 is right for tens of documents |
| 26 | Swap the orchestrator for LangGraph | L | L | No: it hides the control flow the judges are asked to inspect |
| 27 | Streaming tokens from the model to the UI | L | M | No: structured JSON outputs, nothing to read mid-stream |
| 28 | Prompt caching of the system prompts | L | S | Later: runs cost a third of a cent already |
| 29 | Type-check in CI (pyright or mypy) | L | S | Next |
| 30 | Lint and format in CI (ruff) | L | S | Next |
| 31 | Coverage report in CI | L | S | Next |
| 32 | Split `main.py` routes into routers | L | M | Later |
| 33 | Idempotency key on incident creation | L | S | Had it (fingerprint dedupe) |
| 34 | Graceful handling of a runner that raises anything | M | S | Shipped |
| 35 | Circuit state shared across instances | L | M | Later: per instance is enough at this scale |

## Agents and reasoning

| # | Improvement | Impact | Effort | Status |
|---|---|---|---|---|
| 36 | Evidence package built by code before any model call | H | – | Had it |
| 37 | Verbatim evidence check that removes invented lines | H | – | Had it |
| 38 | Retriever can only select documents it actually saw | M | – | Had it |
| 39 | Adversarial verifier, overridden by the policy engine | H | – | Had it |
| 40 | Success criteria required for any plan that changes the system | H | – | Had it |
| 41 | Memory of approvals, rejections and failed fixes | H | – | Had it |
| 42 | Memory of **execution failures** (a plan that failed and rolled back is remembered as not holding) | M | S | Shipped |
| 43 | Confidence calibration check (stated confidence vs. eval outcome) | M | M | Next |
| 44 | A second, differently-prompted analyst for disagreement detection | M | M | Later: doubles cost, unclear gain at 28/28 |
| 45 | Multi-service causal graph for cascades | M | L | Later |
| 46 | Metrics and traces as inputs, not only logs | M | L | Later |
| 47 | Let the verifier call tools | L | M | No: keeps the verifier cheap and its inputs fixed |
| 48 | Auto-approve low-risk plans | M | S | Shipped later (Dec 15) as opt-in autopilot. We first said no because the human gate is the point. The hackathon brief asks for autonomy, and industry practice is graded autonomy, so the gate became a published policy: reversible actions only, confidence at least 80%, sev1 and sev2 only with a page to on-call, rollback if the fix does not hold, every decision in the audit chain |
| 49 | Runbook suggestions when a fix differed from the runbook | L | M | Later |
| 50 | Per-team action catalogs | L | M | Later |

## Evaluation

| # | Improvement | Impact | Effort | Status |
|---|---|---|---|---|
| 51 | 14 labelled scenarios including 6 hard ones | H | – | Had it |
| 52 | Repeat runs and pass^k | H | – | Had it |
| 53 | Hallucinated-evidence rate, first-round policy blocks, cost and time | M | – | Had it |
| 54 | Keyword-only baseline for comparison (9/14) | M | – | Had it |
| 55 | Sandbox outcome per run | H | S | Shipped |
| 56 | Eval refuses to count rule-engine runs as model passes (`rule_engine_used`) | M | S | Shipped |
| 57 | Load test of the orchestration layer | M | S | Shipped |
| 58 | More eval rounds: a second full run, 56 of 56 over four rounds | M | S | Shipped |
| 59 | A second model family in the eval | M | M | Next: needs another key |
| 60 | 30+ scenarios, some from public postmortems | M | L | Later |
| 61 | Adversarial prompt-injection set (10+ variants) | M | M | Next |
| 62 | Nightly eval in CI | L | M | Later: would burn the free quota judges need |
| 63 | Publish per-scenario failure analysis | L | S | Had it (README "what we learned") |

## Reliability and failure handling

| # | Improvement | Impact | Effort | Status |
|---|---|---|---|---|
| 64 | Chaos mode on a real run | H | – | Had it |
| 65 | Circuit breaker on exhausted quotas | H | S | Shipped |
| 66 | Degraded mode banner so rule-engine output is never passed off as a model's | H | S | Shipped |
| 67 | Rule engine placed ahead of the slow keyless provider | M | S | Shipped |
| 68 | Dedupe of alert storms | M | – | Had it |
| 69 | Double-approval lock | M | – | Had it |
| 70 | Health endpoint reports the provider chain | L | – | Had it |
| 71 | Chaos for the executor (a step that fails on demand) | M | S | Shipped |
| 72 | Uptime monitor on the live URL during judging week | M | S | Next: needs an external account |
| 73 | Persist memory across cold starts on the free host | M | M | Later: needs a hosted database |
| 74 | Retry budget shared across concurrent incidents | L | M | Later |

## Security and guardrails

| # | Improvement | Impact | Effort | Status |
|---|---|---|---|---|
| 75 | Fixed action catalog, commands from templates only | H | – | Had it |
| 76 | Shell metacharacters stripped from parameters | H | – | Had it |
| 77 | Secret and email redaction before any model call | H | – | Had it |
| 78 | Prompt-injection test through to execution | H | – | Had it |
| 79 | Per-IP rate limit | M | – | Had it |
| 80 | Security headers and CSP | M | S | Shipped |
| 81 | MCP origin check, DNS-rebinding safe | M | S | Shipped |
| 82 | MCP request size cap | L | S | Shipped |
| 83 | Optional bearer token on the Alertmanager webhook | M | S | Shipped |
| 84 | No approve or execute tool over MCP | H | S | Shipped |
| 85 | Login and per-user approvals | M | L | Later: judges need an open demo |
| 86 | Audit log export (who approved what) | M | S | Had it (trace events and OTel export) |
| 87 | Move inline scripts out so CSP can drop `unsafe-inline` | L | M | Later |
| 88 | Rotate the Gemini key after judging | M | S | Next: owner's step |

## UI and demo (15%)

| # | Improvement | Impact | Effort | Status |
|---|---|---|---|---|
| 89 | One-click sample run and a judge guide on the page | H | – | Had it |
| 90 | Agent timeline with latency, tokens and cost | M | – | Had it |
| 91 | Execution card showing each step's output, check and rollback | H | S | Shipped |
| 92 | "Sandbox says" line next to the human confirmation | M | S | Shipped |
| 93 | MCP command shown on the page with the right URL | M | S | Shipped |
| 94 | 4K narrated video inside the 2–4 minute target | H | – | Had it |
| 95 | Fresh screenshot of the sandbox run in the README (add it to the Devpost gallery too) | M | S | Shipped |
| 96 | Mobile layout check | L | S | Next |
| 97 | Incident deep links that survive serverless instances | L | M | Later |
| 98 | Dark and light theme | L | S | No: no effect on the rubric |

## Docs and submission

| # | Improvement | Impact | Effort | Status |
|---|---|---|---|---|
| 99 | README leads with live link, video, at-a-glance list and measured results | H | – | Had it |
| 100 | MIT licence, credits, limits stated plainly, and this audit | M | S | Shipped |

## What we are deliberately not claiming

- The sandbox is a simulation. It proves the execution engine (ordering, checks, rollback) and, for labelled
  incidents, that the chosen fix is one that addresses the fault. It does not prove a fix on real infrastructure.
- For free-form input the fault is unknown, so the sandbox cannot say whether the symptom cleared. The page says so
  and the human decides.
- The load test measures the orchestrator with a simulated model delay, not a model provider's rate limit.

## Added after the audit

| Area | What | Status |
|---|---|---|
| Real-world utility | Live target: sample incidents run against a real HTTP service that is really broken with the incident's fault; health goes from 503 to 200, wrong fixes leave it down, a failed step restores real state | Shipped |
| Demo clarity | 3 AM hook and "why it is different" table at the top of the README, Devpost text and landing page; one-line overview diagram | Shipped |

## Added on 11 Dec (after the audit)

| Area | What shipped |
|---|---|
| Agents | Read-only investigation of the live service (enforced in code), competing hypotheses, stated confidence, a low-confidence policy rule |
| Retrieval | Hybrid BM25 and embedding search with keyword fallback; a team's own runbooks |
| Execution | Break-it endpoint and button, watch window after the fix, Slack incident card (off until configured) |
| Evaluation | 30 scenarios with 10 injection variants, path scoring, live-service recovery, CI eval gate; two guards added from what the eval found |
| Security | OWASP agentic top 10 mapping with open gaps, hash-chained audit log with a verify endpoint |
| UI | Status banner, pipeline graph, tabs, health chart, guided tour, phone layout, keyboard focus, reduced motion |
