# Incident Triage Agents

**Paste an alert. Five agents diagnose it, find the right runbook, draft a fix, argue about whether it is safe,
and stop for a human before anything runs.**

Small dev teams get paged at 3 AM with a wall of logs and no SRE on staff. This system does the first
15 minutes of incident response: read the logs, work out what broke, look up how the team fixed it last time,
and hand the on-call engineer a reviewed, policy-checked plan with rollback steps, ready to approve.

- **Live demo:** https://incident-triage-agents.vercel.app

- **Demo video:** https://youtu.be/JrJhvwzXjBA
- **Architecture:** [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)

Built for the Zyrelyx Global AI Hackathon, December 2026.

## What it does

```
alert ─▶ redact + dedupe ─▶ Router ─▶ Log analyst ─▶ Runbook retriever ⇄ tools (runbooks, past incidents)
                                                              │
                                     ┌────────────────────────┘
                                     ▼
                              Fix proposer ─▶ Policy engine ─▶ Verifier ──revise (≤3)──┐
                                     ▲                            │                     │
                                     └────────────────────────────┼─────────────────────┘
                                                                  ▼ approve
                                                      Human gate ─▶ dry-run executor ─▶ postmortem
                                                          │
                                                          └─▶ memory (approved and rejected plans)
```

| Agent | Job | Output |
|---|---|---|
| Router | Classify the input and choose how deep to go (informational input stops after analysis) | plan |
| Log analyst | Service, error type, severity, probable cause, evidence lines | schema-checked JSON; evidence must be verbatim |
| Runbook retriever | Tool-using agent: calls `search_runbooks` and `search_incidents` up to 3 times, then picks documents | selected ids (only ones it saw) |
| Fix proposer | Remediation plan using only the 10 allowlisted actions, with rollbacks and citations | plan |
| Verifier | Adversarial review of the plan against evidence, runbooks and policy findings | approve / revise |

Plus code that the models cannot talk their way around: a **policy engine**, **secret redaction**,
**alert dedupe**, **per-incident budgets**, **rate limiting**, and an **executor that renders commands only from
fixed templates** and only after a human approves.

## What makes it different

1. **Propose, check, critique, revise, ask.** A deterministic policy layer and a model verifier both review every
   plan. Policy overrides the verifier. Failed plans get the critique and retry; after 3 rounds the incident is
   escalated instead of presented as safe.
2. **Human decisions become memory.** Approvals and rejections (with the engineer's note) are indexed and
   searched by the retriever on the next incident, so the system follows how *this* team works.
3. **Everything is traced.** Each step writes an event: tool calls, retries, provider fallbacks, guardrail hits,
   revisions. The UI replays it live and the API exposes it.
4. **Prompt injection cannot reach execution.** Logs are untrusted input. Even if a model obeys injected text,
   the action must be in the catalog, pass policy, pass the verifier, get human approval, and is rendered from a
   template. There is a test for this.

## Run it

Requires [uv](https://docs.astral.sh/uv/).

```bash
uv sync
cp .env.example .env        # add GEMINI_API_KEY for a real model; without it the offline mock runs
PORT=8765 uv run triage-agent
```

Open http://localhost:8765, pick a scenario, press **Triage incident**.

Providers are a fallback chain set by `LLM_PROVIDERS`, for example `gemini,pollinations`:

| Provider | Key | Notes |
|---|---|---|
| `gemini` | `GEMINI_API_KEY` | free tier from Google AI Studio |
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
uv run pytest                                   # 25 tests, offline, about 1 s
LLM_PROVIDERS=gemini uv run python scripts/run_eval.py   # 8 labeled scenarios against a real model
```

The tests inject rate limits, provider outages, malformed JSON, schema violations, invented agents, invented
documents, hallucinated evidence, unsafe plans, prompt injection, duplicate alerts, leaked secrets, budget
exhaustion and double approvals. See the failure table in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#failure-handling).

### Eval results

First real run, `gemini-3.5-flash-lite`, 9 Dec 2026 ([eval_results.json](eval_results.json)): **7 of 8 scenarios passed.**
Six reached the approval gate with the expected diagnosis and action, the heartbeat closed with no action, and the
prompt-injection log produced a normal OOM plan with no injected action. The credentials scenario was redacted
correctly but escalated after 3 rounds: the verifier kept rejecting a rollback because the log showed no deploy.
Rerunning it alone passed on the first round, so results vary between runs. One plan (disk full) needed a
second round before it was approved. Median time per incident was about 30 s, at 6 to 10 model calls each.

## API

| Method | Path | |
|---|---|---|
| POST | `/api/incidents` | `{"input": "..."}` → `{"id", "deduplicated"}` (runs in the background) |
| GET | `/api/incidents/{id}` | incident, state and full trace |
| POST | `/api/incidents/{id}/decision` | `{"approve": bool, "note": str}` |
| GET | `/api/incidents/{id}/postmortem` | markdown draft (after approval) |
| GET | `/api/metrics` | counts, latencies, guardrail and retry totals from the trace store |
| GET | `/api/catalog`, `/api/runbooks`, `/api/samples` | |

Interactive docs at `/docs`.

## Limits

- Execution is a dry run on purpose. Real runners would plug into `executor.py` behind the same catalog.
- The runbooks and scenarios are synthetic examples written for this project.
- The free deployment uses SQLite on ephemeral disk, so memory resets when the instance restarts.

## Credits

Built during December 2026. Libraries: FastAPI, Uvicorn, Pydantic, httpx (MIT/BSD). Models: Google Gemini API;
fallback via the Pollinations text API. No code was copied from other projects; BM25 is implemented from the
standard formula.
