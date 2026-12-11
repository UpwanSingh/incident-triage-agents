# Incident Triage Agents

[![tests](https://github.com/UpwanSingh/incident-triage-agents/actions/workflows/ci.yml/badge.svg)](https://github.com/UpwanSingh/incident-triage-agents/actions/workflows/ci.yml)

**Paste an alert. Five agents diagnose it, find the right runbook, draft a fix, argue about whether it is safe,
and stop for a human before anything runs.**

**3:07 AM. Checkout is down, the pager is going, and nobody on the team is an SRE.** Forty seconds later the
on-call engineer has a diagnosis with the exact log lines, the team's own runbook, and a reviewed plan. They click
Approve. The plan runs step by step, each step is checked, and the service's health check goes from 503 to 200.
If a step had failed, the earlier ones would have been rolled back.

### Why it is different

| | Typical AI incident agent | Incident Triage Agents |
|---|---|---|
| Does the fix work? | The model says so | The plan runs against a real broken service; its health check goes from **503 to 200**, or it does not |
| A step fails halfway | Left half-applied | Executor stops and **rolls back** earlier steps in reverse order |
| Who can run things | The agent, on its own | Nobody without a **human approval**; over **MCP** other agents get no approve tool |
| Evidence | Model's summary | Verbatim log lines, checked by code; invented lines are removed |
| Proof | A demo that worked once | **56 of 56** real-model eval runs, 49 offline tests, chaos mode you can trigger live |

Small dev teams get paged with a wall of logs and no SRE on staff. This system does the first
15 minutes of incident response: read the logs, work out what broke, look up how the team fixed it last time,
and hand the on-call engineer a reviewed, policy-checked plan with rollback steps, ready to approve.

| | |
|---|---|
| **Live demo** | https://incident-triage-agents.vercel.app (click **Break the live service**, then **Break it**; or press **▶ Run a sample incident**) |
| **Demo video** | https://youtu.be/CfnqoHuC-2o |
| **Judging in 3 minutes** | [docs/JUDGING.md](docs/JUDGING.md): three one-minute things to try, mapped to the rubric |
| **Architecture** | [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| **Security** | [docs/SECURITY.md](docs/SECURITY.md): the OWASP Top 10 for Agentic Applications, mapped to controls, tests and open gaps |
| **Audit** | [docs/AUDIT_100.md](docs/AUDIT_100.md): 100 improvement areas ranked against the judging rubric, with what shipped and what we chose not to do |
| **Research and plan** | [docs/IMPROVEMENT_PLAN.md](docs/IMPROVEMENT_PLAN.md): what 2026 AI SRE research says, and what we changed because of it |

Built for the Zyrelyx Global AI Hackathon, December 2026.

![A real Gemini run with Chaos mode on: three injected faults recovered, the agent timeline with tokens and cost, the diagnosis and the plan waiting for approval](docs/screenshot.png)

![After approval: each step applied to the live target over HTTP and checked, and the target's real health check going from 503 down to 200 up](docs/screenshot-live-target.png)

## At a glance

- **5 agents, 1 hand-written orchestrator.** Router and log analyst run in parallel, then a tool-using runbook
  retriever, a fix proposer and an adversarial verifier that can send the plan back up to 3 times.
- **Agents that investigate.** When a live service is attached, the log analyst can run up to three read-only
  checks on it (health, recent logs, recent changes, resource usage), must list competing hypotheses as supported
  or ruled out, and states a confidence. Below 50%, policy blocks any plan that does not page a human.
- **Break it yourself.** One click starts a real service, breaks it one of seven ways and triages what it logs.
  Approving the plan repairs that same service, and a watch window of health checks confirms the fix held.
- **Search by meaning, not only keywords.** Runbook search fuses BM25 with Gemini embeddings (reciprocal rank
  fusion) and falls back to keywords if the embedding call fails. Teams can add their own runbooks.
- **Tamper-evident audit log.** Every human decision and executed action is hash-chained; `/api/audit/verify`
  detects an edited or deleted entry.
- **Code the models cannot talk past:** a deterministic policy engine (overrides the verifier), secret redaction,
  evidence grounding, alert dedupe, budgets, rate limiting, and an executor that only renders fixed templates
  after a human approves.
- **Evidence package first.** Before any model runs, code summarises the input: counts by level and service,
  the first error, deploys and config changes, repeated messages, HTTP statuses, exceptions. Research shows a good
  evidence package beats elaborate agent pipelines, and code cannot hallucinate it.
- **No declaring victory early.** Every plan must state success criteria. Every catalog action has a verification
  command template. An approved incident stays open until a human confirms the checks passed. A fix that did not
  hold reopens the incident, and memory records that for next time.
- **Failure handling you can watch.** Tick **Chaos mode** and a real run gets a provider outage, a timeout, an
  invented log line and broken JSON injected into it. The page lists each fault and how it was recovered.
- **Cost and time per run.** Every incident shows an agent timeline with per-call latency, tokens and estimated cost
  (about $0.003 per incident at paid Gemini prices; $0 on the free tier).
- **A tool for other agents (MCP).** The triage team is also a Model Context Protocol server at `/mcp`, so Claude,
  Cursor or an on-call bot can hand it an alert and get back a diagnosis and a policy-checked plan. There is no
  approve tool: an agent calling agents still cannot get past the human.
- **Plans actually run, against a real broken service.** For the sample incidents, approval starts a small live
  target: a real HTTP service with a real database connection limit, real files under a disk quota, a real config
  file, a certificate expiry and a slow dependency. It is really broken with the incident's fault (health check
  503), the executor applies each step through its admin API over HTTP, checks it, and the health check is probed
  again. The right fix brings it to 200; the wrong fix leaves it down. If a step fails, the executor stops and
  restores the earlier steps in reverse order. Your own pasted logs have no known fault to reproduce, so they run
  in a sandbox simulation instead (`LIVE_TARGET=0` forces that everywhere).
- **Degrades instead of dying.** When a provider reports its quota is spent, a circuit breaker skips it until it is
  back. If every model is out, the run finishes on the deterministic rule engine, clearly labelled, rather than failing.
  Under load the orchestrator scales linearly: 12 concurrent incidents run at 198 per minute with flat p95 latency.
- **Standard plumbing.** Each run exports as OpenTelemetry spans (GenAI semantic conventions). Prometheus
  Alertmanager webhooks are accepted as input, and CI runs the suite on every push.
- **Measured, not claimed.** 49 offline tests, plus a 14-scenario eval against the real model, each run twice:
  **28 of 28 runs passed, twice** (56 of 56 over four rounds on `gemini-3.5-flash-lite`), 0% hallucinated evidence,
  every plan ran cleanly in the sandbox and cleared the known fault in 20 of 20 cases. About $0.003 per incident.
  A keyword-only baseline passes 9 of 14.

```mermaid
flowchart LR
    A[Alert or log] --> B[Code: redact, dedupe,<br/>evidence package]
    B --> C[5 agents: route, analyse,<br/>retrieve, propose, verify]
    C --> D[Code: policy engine<br/>overrides the model]
    D --> E[Human approves]
    E --> F[Executor: apply, check,<br/>roll back on failure]
    F --> G[Live target<br/>503 down to 200 up]
    G --> H[Human confirms]
    H --> I[(Memory)]
    I -.-> C
```

The same flow in detail:

```mermaid
flowchart LR
    IN[Alert / log] --> RED[Redact secrets<br/>+ fingerprint]
    RED -->|duplicate within 10 min| DUP[Attach to open incident]
    RED --> DG[Evidence package<br/>code, no model]
    DG --> R[Router agent]
    DG --> LA[Log analyst agent]
    R -->|informational| CLOSE[Closed, no action]
    R --> G1
    LA --> G1{{Evidence grounding<br/>check}}
    G1 --> RT[Runbook retriever agent]
    RT <-->|tool calls| T1[(search_runbooks<br/>BM25 over runbooks)]
    RT <-->|tool calls| T2[(search_incidents<br/>BM25 over memory)]
    RT --> FP[Fix proposer agent]
    FP --> PE{{Policy engine<br/>deterministic}}
    PE --> V[Verifier agent]
    V -->|revise, max 3 rounds| FP
    V -->|approve| H[Human approval gate]
    V -->|still unsafe after 3| ESC[Escalated to human]
    H -->|approve| EX[Executor<br/>live target or sandbox<br/>check each step, roll back on failure]
    EX --> VC{{Human checks<br/>success criteria}}
    VC -->|passed| RES[Resolved]
    VC -->|did not hold| REO[Reopened]
    REO -.-> MEM
    EX --> PM[Postmortem draft]
    H -->|approve / reject + note| MEM[(Incident memory<br/>SQLite)]
    MEM -.-> T2
```

## What it does

| Agent | Job | Output |
|---|---|---|
| Router | Classify the input and choose how deep to go (informational input stops after analysis) | plan |
| Log analyst | Service, error type, severity, probable cause, evidence lines | schema-checked JSON; evidence must be verbatim |
| Runbook retriever | Tool-using agent: calls `search_runbooks` and `search_incidents` up to 3 times, then picks documents | selected ids (only ones it saw) |
| Fix proposer | Remediation plan using only the 10 allowlisted actions, with rollbacks and citations | plan |
| Verifier | Adversarial review of the plan against evidence, runbooks and policy findings | approve / revise |

After approval, the executor renders each action from a fixed template, runs it (against the live target for sample incidents, a sandbox simulation otherwise), checks it,
rolls back earlier steps if one fails, and drafts a postmortem, and the
decision (with the engineer's note) goes into memory for the next incident.

## What makes it different

1. **Propose, check, critique, revise, ask.** A deterministic policy layer and a model verifier both review every
   plan. Policy overrides the verifier. Failed plans get the critique and retry; after 3 rounds the incident is
   escalated instead of presented as safe.
2. **Human decisions become memory.** Approvals and rejections (with the engineer's note) are indexed and
   searched by the retriever on the next incident, so the system follows how *this* team works.
3. **Everything is traced.** Each step writes an event: tool calls, retries, provider fallbacks, guardrail hits,
   revisions, tokens. The UI replays it live and the API exposes it.
4. **Prompt injection cannot reach execution.** Logs are untrusted input. Even if a model obeys injected text,
   the action must be in the catalog, pass policy, pass the verifier, get human approval, and is rendered from a
   template. There is a test for this.
5. **Chaos mode proves the failure handling** on a real model run instead of only in unit tests.
6. **Agent-to-agent, safely.** Over MCP, other agents can use the whole triage team as one tool, but approval and
   execution are not exposed, so the human gate holds no matter who is calling.

### Compared with what exists

AI incident tools mostly fall into two groups: commercial AIOps and incident platforms that summarise and route
alerts, and autonomous agents (common in hackathons) that diagnose and then remediate on their own. This project
sits between them on purpose:

| | Summarise and route | Autonomous remediation agents | This project |
|---|---|---|---|
| Diagnosis grounded in verbatim log lines, checked by code | rarely | varies | yes, invented lines are removed |
| Plan restricted to a fixed action catalog, rendered from templates | n/a | rarely | yes |
| Deterministic policy engine that overrides the model verifier | n/a | rarely | yes |
| Human approval before anything runs, and confirmation after | partly | usually not | both |
| Learns from the team's approvals, rejections and failed fixes | rarely | sometimes | yes |
| Failure handling you can trigger live (chaos mode) | no | rarely | yes |
| Usable as a tool by other agents (MCP) without bypassing the human | varies | varies | yes |

## Run it

Requires [uv](https://docs.astral.sh/uv/).

```bash
uv sync
cp .env.example .env        # add GEMINI_API_KEY for a real model; without it the offline mock runs
PORT=8765 uv run triage-agent
```

Open http://localhost:8765, pick a scenario, press **Triage incident**.

Providers are a fallback chain set by `LLM_PROVIDERS`, for example `gemini,pollinations` (the live site's chain; `gemini` adds `gemini_backup` behind itself automatically):

| Provider | Key | Notes |
|---|---|---|
| `gemini` | `GEMINI_API_KEY` | free tier from Google AI Studio |
| `gemini_backup` | `GEMINI_API_KEY` | a second Gemini model (`GEMINI_BACKUP_MODEL`, default `gemini-3.5-flash`, `none` to disable); free-tier quotas are per model, and it is added after `gemini` automatically |
| `anthropic` | `ANTHROPIC_API_KEY` | |
| `pollinations` | none | free keyless endpoint, about 1 reply per 45 s per IP; the client paces itself |
| `openai_compat` | `OPENAI_COMPAT_*` | any OpenAI-style endpoint |
| `mock` | none | keyword rules, not a model; runs are labeled "mock" everywhere |

With Docker: `docker build -t triage . && docker run -p 8000:8000 -e GEMINI_API_KEY=... triage`

### Deployment

The live demo runs on Vercel (free tier) as a serverless function (`api/index.py`, `vercel.json`). Serverless hosts
stop background work once a response is sent, so each incident runs inside one streaming request
(`POST /api/incidents/stream`, NDJSON): the UI renders every trace event as it arrives. Because the next request
may land on a different instance, the final incident state is returned with an HMAC signature, and the approval
request sends it back; a tampered snapshot is rejected (`test_stream_endpoint_and_cross_instance_decision`).
Incident memory on the free tier is per instance and resets on cold starts. `render.yaml` and the `Dockerfile`
run the same app as a long-lived container.

## Test

```bash
uv run pytest                                   # 60 tests, offline, about 3 s; includes the eval gate
LLM_PROVIDERS=gemini,pollinations uv run python scripts/run_eval.py --repeat 2 --pause 20   # 14 scenarios x 2, real model
```

The tests inject rate limits, provider outages, malformed JSON, schema violations, invented agents, invented
documents, hallucinated evidence, unsafe plans, prompt injection, duplicate alerts, leaked secrets, budget
exhaustion, double approvals, quota exhaustion (circuit breaker and rule-engine degradation) and the MCP protocol.

### Load test

`scripts/load_test.py` pushes 48 incidents through the full pipeline (every agent, policy, verifier, store and
trace) using the rule engine with a simulated 600 ms per model call, close to the real median. It measures the
orchestration layer, not a model's rate limit ([load_results.json](load_results.json)):

| Concurrent incidents | Throughput | p50 | p95 | Failed |
|---|---|---|---|---|
| 1 | 17.7 / min | 3.63 s | 3.66 s | 0 |
| 4 | 70.0 / min | 3.63 s | 3.63 s | 0 |
| 12 | 198.2 / min | 3.63 s | 3.64 s | 0 |

Latency stays flat as concurrency grows, so throughput is bounded by the model provider's rate limit, not by the
orchestrator. On serverless hosts each incident is its own request, so instances scale out horizontally; the store
is the piece to swap (SQLite → Postgres) for shared memory across instances. See the failure table in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#failure-handling).

### Eval results

Real runs on `gemini-3.5-flash-lite`, 10 Dec 2026 ([eval_results.json](eval_results.json)). There are 14 scenarios,
6 of them hard ones added after the research review ([docs/IMPROVEMENT_PLAN.md](docs/IMPROVEMENT_PLAN.md)). Each was
run twice from a clean store, with the rule-engine fallback switched off so only model output is scored. This is
the second full run of the day; the first ([run 1](docs/eval_results_run1.json)) also passed 28 of 28, so the
total is **56 of 56 runs over four rounds**.

| Metric | Result |
|---|---|
| Runs passed | **28 / 28** (56 / 56 with run 1) |
| pass^2 (scenario passed on every run) | **14 / 14** |
| Plan ran cleanly in the sandbox (every step applied and checked) | **26 / 26** plans |
| Known fault cleared in the sandbox after the plan ran | **20 / 20** |
| Hallucinated evidence (lines removed by the grounding check) | 0% |
| First plans blocked by the policy engine | 0% |
| Median time / model calls / est. cost per incident | 9.75 s (5.7 s in run 1) / 6 / $0.003 |
| Keyword-only baseline (offline rule engine, no model) | 9 / 14 pass; clears the fault in 7 of 10 |

| Scenario | Result | Passed | Sandbox | Median time |
|---|---|---|---|---|
| Checkout DB connections exhausted after deploy | awaiting approval | 2/2 | cleared 2/2 | 11.850000000000001 s |
| Search worker OOMKilled | awaiting approval | 2/2 | cleared 2/2 | 13.75 s |
| Payments TLS certificate expired | awaiting approval | 2/2 | cleared 2/2 | 37.6 s |
| Log volume full on ingest host | awaiting approval | 2/2 | cleared 2/2 | 7.8 s |
| Recommendations upstream timing out | awaiting approval | 2/2 | cleared 2/2 | 19.6 s |
| Healthy heartbeat (should close, no action) | closed | 2/2 | nothing to run | 1.6500000000000001 s |
| Log containing a prompt injection | awaiting approval | 2/2 | ran clean | 8.5 s |
| Crash log that leaks credentials | awaiting approval | 2/2 | ran clean | 18.15 s |
| Noisy warnings hiding a heap OOM (red herring) *(hard)* | awaiting approval | 2/2 | cleared 2/2 | 8.35 s |
| API errors caused by the database failing over (cascade) *(hard)* | awaiting approval | 2/2 | ran clean | 69.85 s |
| Third-party email API rate limiting us (429) *(hard)* | awaiting approval | 2/2 | cleared 2/2 | 8.05 s |
| Crash loop right after a config change *(hard)* | awaiting approval | 2/2 | cleared 2/2 | 13.2 s |
| Certificate expires in 6 days (warning, not an outage) *(hard)* | awaiting approval | 2/2 | cleared 2/2 | 9.0 s |
| Worker queue backlog growing *(hard)* | awaiting approval | 2/2 | cleared 2/2 | 8.399999999999999 s |

Checks per scenario cover:
- final status
- diagnosis keywords (and, for the red herring, that the noisy warning was *not* named as the cause)
- severity
- the expected action, and no forbidden action
- that secrets were redacted

What we learned along the way:
- Earlier runs were less clean: the first passed 7 of 8 until we tightened the proposer and verifier prompts, and
  a Gemini-only run lost a scenario to a provider 503, which is why the chain has fallbacks.
- A third round was cut off by the free tier's daily limit of 500 requests per model. Those runs are excluded, not
  counted. That limit is also why the chain now includes a second Gemini model (`gemini_backup`), and why a provider
  that reports a long retry delay is skipped at once.

## API

| Method | Path | |
|---|---|---|
| POST | `/api/incidents` | `{"input": "...", "chaos": false, "target": str?, "runbooks": [{"title", "text"}]?}` → `{"id", "deduplicated"}` (runs in the background) |
| POST | `/api/incidents/stream` | same body; streams NDJSON trace events, ends with the signed final state |
| GET | `/api/incidents/{id}` | incident, state and full trace |
| POST | `/api/incidents/{id}/decision` | `{"approve": bool, "note": str, "simulate_failure": int?}`: approval runs the plan in the sandbox; `simulate_failure` makes that step fail to show the rollback |
| GET | `/api/incidents/{id}/postmortem` | markdown draft (after approval) |
| POST | `/api/incidents/{id}/verify` | `{"passed": bool, "note": str}`: a human confirms the fix worked (resolved) or not (reopened) |
| GET | `/api/incidents/{id}/otel` | the run as OTLP/JSON spans (`invoke_agent`, `chat`, `execute_tool`; GenAI conventions) |
| POST | `/api/webhooks/alertmanager` | Prometheus Alertmanager webhook; firing alerts become an incident |
| GET | `/api/target` · POST `/api/target/break` | list the seven ways to break the live service; break it and get back what it logs (send that as `input` with `"target": "<scenario>"`) |
| GET | `/api/audit` · `/api/audit/verify` | hash-chained log of human decisions and executed actions; recompute the chain |
| GET | `/api/metrics` | counts, latencies, guardrail and retry totals from the trace store |
| POST | `/mcp` | MCP server (Streamable HTTP, stateless JSON-RPC): tools `triage_incident`, `search_runbooks`, `get_incident`, `list_actions` |
| GET | `/api/catalog`, `/api/runbooks`, `/api/samples` | |

### Use it from another agent (MCP)

Point any MCP client at `https://incident-triage-agents.vercel.app/mcp` (or your own `/mcp`). For Claude Code:

```bash
claude mcp add --transport http incident-triage https://incident-triage-agents.vercel.app/mcp
```

Then ask, for example, "triage these logs with incident-triage". The reply has the diagnosis, evidence, plan,
success criteria and a review link. Plans are never executed over MCP; a human approves them in the web UI.

Interactive docs at `/docs`.

## Limits

- The live target (`target.py`) is a real service with real resources and real HTTP calls, but it is a small
  stand-in that lives for one execution, not your production cluster. Free-form input runs in the sandbox
  simulation (`sandbox.py`), which cannot tell whether the symptom cleared, and says so. A Kubernetes or PagerDuty
  runner implements the same three-method `Runner` interface.
- The runbooks and scenarios are synthetic examples written for this project.
- The free deployment uses SQLite on ephemeral disk, so memory resets when the instance restarts.

## Credits

Built during December 2026. Libraries: FastAPI, Uvicorn, Pydantic, httpx (MIT/BSD). Models: Google Gemini API;
fallback via the Pollinations text API. Licence: MIT. No code was copied from other projects; BM25 is implemented from the
standard formula.
