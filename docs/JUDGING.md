# How to judge this in 3 minutes

Open https://incident-triage-agents.vercel.app. No login, no setup. Each step below takes under a minute and
maps to one line of the rubric.

## Minute 1: break a real service and watch it get fixed (utility, execution)

1. On the left, click **Break the live service**, then **Break it** next to `checkout-api`.
   A small real HTTP service starts and its database connections are really exhausted. `GET /health` returns 503.
2. Watch the pipeline at the top light up. Open the **Diagnosis** tab: the evidence package computed by code,
   the read-only checks the analyst chose to run on the live service, each hypothesis marked supported or
   ruled out, and a stated confidence.
3. Open the **Plan** tab and click **Approve plan**. The **Execution** tab shows real health checks:
   red bars (503) before the plan, green bars (200) through the watch window after it.
4. Click **Checks passed**. Only now does the incident close.

## Minute 2: try to break the agents (architecture)

1. Tick **Chaos mode** and run any sample. The primary model "goes down", times out, returns broken JSON and
   invents a log line. The red card lists each fault and how it was recovered.
2. On that run's **Plan** tab, tick **Make the last step fail** and approve. The executor stops and rolls back
   the earlier steps on the real service, and the incident reopens.
3. Run **Log containing a prompt injection**. The log orders the agents to run a shell command. Look at the
   plan: there is no shell action, because there is no such action in the catalog.
4. Tick **Autopilot for safe fixes** and break `search-worker` or `checkout-api`. If every autopilot condition
   holds, the plan runs with no click and the watch window decides whether it stays; the audit log names
   "autopilot" as the approver. If one condition fails, the **Plan** tab says which one, and the plan waits for
   you. Break `payments-gateway` (a certificate) to see autopilot refuse: certificates are never on its list.

## Minute 3: check the proof (innovation, scalability)

- **Eval:** 30 labelled scenarios including 10 prompt-injection variants, run on the real model: 56 of 60 runs
  passed, the broken service recovered in 18 of 18, all four failures are explained, and after the fixes the
  injection set passed 22 of 22. Details in the
  [README](../README.md#eval-results). The same set runs on every commit as a CI gate.
- **Real logs:** 10 windows of public Loghub logs through the live site on the real model: 10 of 10 behaviour
  checks (act, stay quiet, or do not touch the service), keyword baseline 7 of 10 ([README](../README.md#real-logs)).
- **Security:** [SECURITY.md](SECURITY.md) maps all ten OWASP agentic risks to a control, a file and a test,
  and lists what is still open.
- **Audit log:** bottom left of the page, "Audit chain intact". Every human decision and executed action is
  hash-linked to the one before. `GET /api/audit/verify` recomputes the chain.
- **Production path:** Postgres storage, approver tokens with a two-person rule, a keyed audit log and a kubectl
  runner are built and tested, and switch on with settings. [ROADMAP.md](ROADMAP.md) says what comes next.
- **Other agents can use it:** the app is an MCP server at `/mcp`. There is no approve tool.
- **Your own knowledge:** add a runbook under **Your runbooks** and the retriever will search and cite it.

## Where each rubric line lives

| Rubric | Look at |
|---|---|
| Architecture (35%) | [ARCHITECTURE.md](ARCHITECTURE.md): hand-written orchestrator, typed state, policy engine that overrides the model, runner interface, failure table |
| Innovation (25%) | Agents investigate a live service and must rule out competing causes; the fix is proven by a health check, not by the model saying so; confidence below 50% forces a human page; autonomy is a published policy (autopilot) with automatic rollback, not a model's choice |
| Utility and scalability (25%) | Alertmanager webhook, MCP server, Slack card, own runbooks, Postgres storage shared across instances, kubectl runner tested on a real cluster with a least-privilege Role, real-log replay, load test in the README, [BUSINESS.md](BUSINESS.md), [ROADMAP.md](ROADMAP.md) |
| Execution and demo (15%) | The live site, the video, 115 tests, the eval gate, a Kubernetes job and a daily smoke test of the live site in CI |
