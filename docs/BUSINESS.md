# Business case

**Who pays:** the engineering manager who owns on-call for a product team of 20 to 200 engineers, with no
dedicated SRE. **What they buy:** fewer minutes from alert to a fix someone trusts, and fewer people woken for
incidents that already have a runbook. **Why now:** AI SRE agents became a product category in 2026, but most of
them either only summarise, or act on their own where most teams will not let them.

Figures marked *measured* come from this repository. Figures marked *estimate* or *plan* are not results.

## The problem in numbers

| Fact | Figure | Source |
|---|---|---|
| Downtime cost for the Global 2000 | $600 billion a year, over $900,000 an hour per company | [Splunk, The Hidden Costs of Downtime 2026](https://www.splunk.com/en_us/blog/cio-office/ai-downtime-risks-resilience.html) (2,000 executives) |
| Tools open during a live incident | 83% of teams use four or more | NeuBird 2026 survey of 1,039 practitioners, as reported by [cloudai.pt](https://cloudai.pt/ai-sre-agents-resolve-11-4-of-real-incidents-vendors-sell-you-70/) |
| How far autonomous agents get on their own | 11.4% of realistic Kubernetes incidents resolved | IBM Research ITBench, [same article](https://cloudai.pt/ai-sre-agents-resolve-11-4-of-real-incidents-vendors-sell-you-70/) |
| Why long autonomous fixes fail | 85% per step over 10 steps is about 20% end to end | same |

The last two rows are the design brief. Investigation is where agents already help. Execution is where they
fail, so execution here is short, checked per step, rolled back on failure, and gated by policy and a person.

## Unit economics (measured)

| | |
|---|---|
| Model cost per incident | about $0.004 (median of the real-model eval, Gemini Flash-Lite list prices) |
| Time from alert to a plan waiting for approval | median 22 s, most of it free-tier pacing |
| Model calls per incident | median 7 |
| 1,000 incidents a month | about $4 of model spend |
| Hosting | one serverless function or small container, plus a small Postgres |

Gross margin is not the risk. Trust is: whether the first plan is right often enough that engineers approve it.

## Value to one team (estimate, with the arithmetic shown)

A team with 30 paged incidents a month. If the first plan saves 15 minutes of reading logs and finding the
runbook on half of them, that is 15 × 15 = 225 engineer-minutes a month, before counting shorter outages.
At a loaded cost of $100 an hour, that is $375 a month from triage time alone. The design-partner month in
[ROADMAP.md](ROADMAP.md) is how these two inputs (how often the plan is right, minutes saved) get measured
instead of assumed.

## Pricing (plan, not tested with customers)

Per service monitored, because cost to serve is close to zero and value grows with services:

- **Free:** one team, up to 5 services, human approval only.
- **Team:** $20 per service a month: autopilot for safe fixes, Slack, Postgres, approver tokens, audit export.
- **Enterprise:** single sign-on, kubectl runner with the Role in [deploy/rbac.yaml](../deploy/rbac.yaml),
  bring your own model provider, data residency.

## How it differs from named products

Vendor capabilities below are as their makers and a 2026 vendor round-up describe them
([Vibranium Labs, Top 10 AI SRE agents 2026](https://vibraniumlabs.ai/blog/top-ai-sre-agents), itself a vendor):
read them as claims, not tests.

| Product | What it leads with | Where this project differs |
|---|---|---|
| Datadog Bits AI SRE | Tests hypotheses across Datadog logs, metrics and traces | Works from any log or Alertmanager alert, not one vendor's telemetry; open source |
| Resolve AI, Traversal | Service graph and parallel or causal investigation | Smaller scope (one service per incident), but the fix is executed and proven on the service, not only diagnosed |
| incident.io AI SRE, PagerDuty SRE Agent | Agents inside the incident tool: postmortems, PRs, on-call learning | No platform to buy first; other agents call it over MCP and still cannot approve |
| Azure SRE Agent | A permissions model for autonomous mitigations | Same idea of bounded autonomy, but the rules are code anyone can read (`policy.autopilot_blockers`), every autopilot decision is in a hash-chained audit log, and a fix that does not hold is rolled back |
| Autonomous agents common at hackathons | Diagnose and act alone | Catalog-only actions rendered from templates, policy overrides the model, a person or a published policy approves |

## Go to market (plan)

1. **Distribution through other agents.** The MCP server lets Claude, Cursor or an on-call bot call triage
   today. That is a channel with no sales motion.
2. **Prometheus shops first.** The Alertmanager webhook means a team on open-source monitoring can try it in
   an afternoon.
3. **One design partner, one month, on staging** (see [ROADMAP.md](ROADMAP.md)), with the two numbers above
   published whatever they are.

## Risks

- **Synthetic proof.** Mitigated in part by a replay of real public logs ([README](../README.md#real-logs));
  real incident history from a partner is still the next step.
- **A wrong but allowed action.** Autopilot only runs reversible catalog actions, and rolls them back if the
  service does not stay healthy. Everything else waits for a person.
- **Incumbents bundle this.** Datadog, PagerDuty and incident.io sell to the same buyer. The wedge is teams
  that do not pay for those platforms, and agents that need a safe triage tool over MCP.
