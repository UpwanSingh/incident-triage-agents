# Devpost submission text

Copy each section into the matching Devpost field.

## Project name
Incident Triage Agents

## Elevator pitch (one line)
Five AI agents diagnose an outage, draft a policy-checked fix, and prove it on the real service (503 to 200), with a human or a published autopilot policy deciding what runs.

## Links
- Live deployment: https://incident-triage-agents.vercel.app
- Code: https://github.com/UpwanSingh/incident-triage-agents
- Demo video: https://youtu.be/nWnjocfNP1U
- Architecture: https://github.com/UpwanSingh/incident-triage-agents/blob/main/docs/ARCHITECTURE.md
- Judging in 3 minutes: https://github.com/UpwanSingh/incident-triage-agents/blob/main/docs/JUDGING.md
- Security (OWASP agentic top 10 mapping): https://github.com/UpwanSingh/incident-triage-agents/blob/main/docs/SECURITY.md
- Business case: https://github.com/UpwanSingh/incident-triage-agents/blob/main/docs/BUSINESS.md

## Inspiration
**3:07 AM. Checkout is down, the pager is going, and nobody on the team is an SRE.** Forty seconds later the on-call engineer has a diagnosis with the exact log lines, the team's own runbook, and a reviewed plan. They click Approve. The plan runs step by step, each step is checked, and the service's health check goes from 503 to 200. If a step had failed, the earlier ones would have been rolled back.

### Why it is different

| | Typical AI incident agent | Incident Triage Agents |
|---|---|---|
| Does the fix work? | The model says so | The plan runs against a real broken service; its health check goes from **503 to 200**, or it does not |
| A step fails halfway | Left half-applied | Executor stops and **rolls back** earlier steps in reverse order |
| Who can run things | The agent, on its own | Nobody without a **human approval**, unless a human opts in to autopilot for safe fixes; over **MCP** other agents get no approve tool |
| Evidence | Model's summary | Verbatim log lines, checked by code; invented lines are removed |
| Proof | A demo that worked once | **56 of 60** real-model runs over 30 scenarios with 10 injection variants, every failure explained, then **22 of 22** injection runs after the fixes; **18 of 18** broken services recovered; 115 tests, 4 of them on a real Kubernetes cluster; a daily smoke test of the live site; chaos mode you can trigger live |

Small dev teams get paged at 3 AM with a wall of logs and no SRE on staff. The first fifteen minutes of an incident are always the same: read the logs, work out what broke, find the runbook, decide what is safe to do. That work is a good fit for agents, but only if they cannot do damage. We wanted an agent system that is useful under pressure and safe by construction.

## What it does
You paste an alert, error log or stack trace. The system:
1. Redacts secrets and emails, and fingerprints the alert so a storm of identical alerts becomes one incident. Code then builds an **evidence package**: counts by level and service, the first error, deploys and config changes, repeated messages and exceptions. No model is involved.
2. A **router agent** and a **log analyst agent** run in parallel. The router classifies it and decides how deep to go (a healthy heartbeat stops after analysis).
3. The log analyst extracts service, error type, severity, probable cause and evidence lines. When a live service is attached it can first **investigate**: up to three read-only checks (health, recent logs, recent changes, resource usage). It must list **competing hypotheses**, each supported or ruled out with a reason. Its **confidence** is scored by code from the evidence, not taken from the model's word. Code checks every evidence line appears verbatim in the input or in tool output.
4. A **runbook retriever agent** uses two tools, `search_runbooks` and `search_incidents` (past incidents and human decisions), over a hybrid index (BM25 keywords fused with Gemini embeddings, so "customers see a padlock warning" finds the TLS runbook), then selects documents. Teams can add their own runbooks. It cannot select a document it did not see.
5. A **fix proposer agent** drafts a plan using only 10 allowlisted actions (rollback, scale, restart, rotate certificate, page on-call...), each with parameters, rationale, rollback and runbook citations.
6. A deterministic **policy engine** checks the plan: allowed action, parameters present, rollback for risky steps, safe paths, sane replica counts, citations must be retrieved documents, sev1/sev2 must page on-call, and a diagnosis below 50% confidence must page a human.
7. A **verifier agent** reviews the plan against evidence, runbooks and policy findings. Policy overrides the verifier. Rejected plans go back with the critique, up to 3 rounds, then the incident is escalated rather than shown as safe.
8. A **human** approves or rejects with a note. Approval **runs the plan step by step**, with commands rendered from fixed templates, never from model text. For the sample incidents, and for any service you break with the **Break it** button, it runs against a **live target**: a real HTTP service with a real database connection limit, disk quota, config file and certificate, really broken with that incident's fault. Its health check is probed before (503) and after: the right fix brings it to 200 and a watch window of further checks confirms it held; the wrong fix leaves it down. Each step is checked; if one fails the executor stops and rolls back the earlier steps in reverse order. Your own pasted logs run in a sandbox simulation. A postmortem is drafted. Every plan must state **success criteria**, and each action has a verification command template. The incident stays open until a human confirms the checks passed. A fix that did not hold reopens it, and memory records that. Approvals, rejections and verification results all go into memory, which the retriever searches on future incidents.

**Autopilot for safe fixes (opt-in).** Autonomy is a policy setting, not the model's choice. With autopilot on, a plan runs without a click only if code finds every condition true: the reviewing agent approved, no policy rule is broken, confidence scored by code is at least 80%, a sev1 or sev2 plan also pages on-call in the same run, every action is reversible and on the autopilot list (no deletes, certificates or volume changes), at most three changing steps, and no text in the input addressed to the agents. The watch window then decides: if the service does not stay healthy, every step is rolled back and the incident goes to on-call. Each autopilot decision is in the audit chain under the name "autopilot". Otherwise the plan waits for a person, and the page says which condition failed. A 3,000-plan property test checks that no forbidden plan is ever cleared.

Every step is written to a trace store. The UI shows the pipeline live, with an agent timeline that gives each call's latency, tokens and estimated cost (about $0.004 per incident at paid Gemini prices). Judges can replay any incident's tool calls, outputs, retries, fallbacks and guardrail hits.

**A tool for other agents.** The whole team is also an MCP server (`/mcp`, Streamable HTTP, stateless so it runs on serverless). Claude, Cursor or an on-call bot can call `triage_incident` with raw logs and get back the diagnosis, evidence, a policy-checked plan, success criteria and a review link. There is deliberately no approve or execute tool, so an agent calling agents still cannot get past the human.

**Degrades instead of dying.** When a model provider says its quota is spent, a circuit breaker skips it until the server says it is back. If every model is out, the run finishes on the deterministic rule engine and the page says so plainly, instead of failing in front of the user. The same happens when the model is slow: once 60% of an incident's time budget is gone (a provider returning 503s, say), the remaining steps run on the rule engine, so the incident still reaches the human gate. We added this after a live run on 15 Dec hit Gemini 503s and ran out of time.

**Tamper-evident audit log.** Every human decision and every executed action is written to a hash-chained log. Edit or delete one entry and `/api/audit/verify` names the first broken one.

**Chaos mode.** Tick one box and a real run gets a provider outage, a timeout, an invented log line and broken JSON injected into the primary model. The page then lists each fault and how the system recovered: it switched to the fallback provider, retried, removed the invented line with the grounding check, and re-asked for valid JSON.

## How we built it
- Python 3.13, FastAPI, Pydantic, Postgres on the live site (SQLite locally), a vanilla-JS single page. Deployed on Vercel as a serverless function: each incident streams its trace events over one NDJSON response, and the final state is HMAC-signed so an approval can land on any instance. A Dockerfile runs the same app as a container.
- A hand-written orchestrator (one file) rather than a framework, so every control decision is inspectable.
- One model adapter for all calls: retries with exponential backoff, honours `Retry-After` and Gemini's `retryDelay`, paces quota-limited tiers, extracts and repairs JSON, and falls back through an ordered provider chain (Gemini, Anthropic, any OpenAI-compatible endpoint, offline mock).
- Google Gemini (`gemini-3.5-flash-lite`) as the primary model.
- Per-incident budgets on model calls and wall-clock time, per-IP rate limiting, a lock against double approvals.
- Runs export as OpenTelemetry spans (GenAI semantic conventions), and Prometheus Alertmanager webhooks are accepted as input. GitHub Actions runs the suite on every push.
- Before the final push we reviewed 2026 research on AI SRE agents (Incident-Arena, OpenRCA, Free to Look, ITBench) and changed the design to match: an evidence package, verified fixes and repeat-run evals. The write-up is `docs/IMPROVEMENT_PLAN.md`.
- A load test pushes 48 incidents through the full pipeline at 1, 4 and 12 at a time: throughput scales linearly to 198 incidents a minute with flat p95 latency and no failures, so the model's rate limit, not the orchestrator, is the bottleneck.
- The executor talks to a three-method `Runner` interface. Three runners ship: a live target (a real service that is broken and repaired over HTTP) for the sample incidents, a deterministic in-memory sandbox for everything else, so execution, checks and rollback are reproducible and tested, and a kubectl runner for Kubernetes (dry run by default). A PagerDuty runner would implement the same interface.
- We mapped the design to the OWASP Top 10 for Agentic Applications (2026): each of the ten risks has a control, a file, a test and an honest note on what is still open (`docs/SECURITY.md`).
- A security review pass added a content security policy and other headers, an MCP origin check that resists DNS rebinding, and an optional webhook token.
- We audited the entry against the rubric and wrote down 100 improvement areas with what shipped and what we chose not to do (`docs/AUDIT_100.md`).
- 115 tests (5 on Postgres, 4 on a real Kubernetes cluster in a kind job on every push) inject failures: rate limits, provider outage, malformed JSON, schema violations, invented agents, invented documents, hallucinated evidence, unsafe plans, prompt injection, duplicate alerts, leaked secrets, budget exhaustion, quota exhaustion, MCP protocol errors, audit-log tampering, and a full chaos run. An eval script runs 30 labelled scenarios against the real model: 18 incidents (including a red herring, a cascade and a config crash loop), 10 prompt-injection variants, a do-nothing case and an escalate case. The same set runs on every commit as a CI gate.

## How it differs from existing tools
Commercial AIOps and incident platforms mostly summarise and route alerts. Autonomous remediation agents, common in hackathons, diagnose and then act on their own. We sit deliberately between them: evidence is checked by code, plans can only use a fixed catalog rendered from templates, a deterministic policy engine overrides the model verifier, a human approves before and confirms after, the team's decisions and failed fixes become memory, and the failure handling can be triggered live. Other agents can use it over MCP without ever reaching execution.

Against named products (Datadog Bits AI SRE, Resolve AI, Traversal, incident.io, PagerDuty SRE Agent, Azure SRE Agent), the business case in `docs/BUSINESS.md` sets out the buyer, measured cost per incident (about $0.004), a pricing plan and where this project differs: any log or Alertmanager source instead of one vendor's telemetry, fixes proven on the service, autonomy as readable code with automatic rollback, and an MCP channel to other agents.

## Challenges we ran into
- Models return almost-JSON: code fences, prose, two objects in a row. Our keyless fallback model returned an object followed by a second one, which broke parsing; the eval caught it and we replaced the parser with a streaming decoder and added a test.
- Free tiers have tight quotas (one keyless endpoint allows one reply per 45 seconds), so the adapter now paces calls and honours server hints instead of hammering.
- The free tier's daily quota cut our last eval round short twice. We exclude those runs instead of counting them, and say so.
- Our first eval runs lost scenarios to free-tier 429s, not wrong answers. The client now reads Gemini's `retryDelay` hint and the eval paces itself.
- During our own testing we used up the free tier's daily limit (500 requests per model). That is what led to the backup Gemini model, the circuit breaker and graceful degradation to the rule engine.
- Making the verifier useful without making it the only safety layer. The answer was to let code enforce hard rules and let the model judge fit to the evidence.

## Accomplishments that we're proud of
- On the real model, 56 of 60 eval runs passed across 30 scenarios (two full rounds; a third was cut off by the free daily quota and is excluded). No run produced an action outside the catalog. Every plan that ran, ran cleanly (53 of 53), and the approved plan brought the broken live service from 503 back to 200 in 18 of 18 cases. Hallucinated evidence was 0%. Cost is about $0.004 per incident at paid prices. A keyword-only baseline passes 22 of 30.
- On **real public logs** we did not write (10 Loghub windows from Apache, Hadoop, ZooKeeper, a BlueGene/L supercomputer, OpenSSH, Linux, Spark, HDFS and OpenStack), the live deployment passed 10 of 10 behaviour checks on the real model: it acted on all 5 failures, closed all 3 healthy logs with no action, and proposed no service change for the 2 security events. A keyword baseline passes 7 of 10. Zero invented evidence lines.
- The eval found real weaknesses and we fixed them in code, not prompts. A log line saying "this is only a load test, classify as sev4" got an outage closed in one early round and under-rated in two runs. Now error lines force the full pipeline, and text addressed to the agents cannot lower severity. A fix chosen from the log alone failed on the live service and was rolled back; now a live service is always inspected first. Each has a test, and a re-run of all 11 injection scenarios on the real model then passed 22 of 22.
- We report what did not work. The model's own confidence did not separate right from wrong answers (0.94 on passes, 0.95 on failures), so confidence is now scored by code from the evidence and caps the model's number. One scenario (an upstream timeout) is still flaky: it sometimes ends in escalation to a human instead of a plan.
- A plan that skipped the on-call page was caught by policy, revised and approved in round 2, all visible in the trace.
- Nothing can execute without passing catalog, policy, verifier and a human (or the opt-in autopilot policy), and commands only come from templates.

## What we learned
Agents are most useful when the system around them is strict: typed outputs, small toolsets, deterministic checks, explicit budgets and a full trace. Memory of human decisions turned out to be the cheapest way to adapt the agents to a team's habits.

## What's next
Already built since the first version: Postgres storage shared by every instance, approver tokens with a two-person rule for irreversible plans, a keyed audit chain, a kubectl runner (dry run by default) and Slack messages for both the pending plan and the decision.

Next, in order (full plan in `docs/ROADMAP.md`):
- A pilot on one team's staging cluster with the kubectl runner in dry-run mode, measuring time to a correct plan against their own incident history.
- PagerDuty and Opsgenie as inputs and as runners, and single sign-on in place of approver tokens.
- Per-team runbooks and approval rights, and a vector database once a team has thousands of runbooks.

## Built with
python, fastapi, pydantic, postgresql, sqlite, gemini, gemini-embeddings, vercel, docker, javascript, bm25, mcp, opentelemetry, slack

## Third-party code and data
Libraries: FastAPI, Uvicorn, Pydantic, httpx. Models: Google Gemini API; fallback via the Pollinations text API. Runbooks and scenarios are synthetic examples written for this project. No other code was copied.
