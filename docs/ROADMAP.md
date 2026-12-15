# Roadmap: from this repository to a product a team runs

This page says what is built, what a first customer would need next, and what it would cost to run. Numbers
that come from this repository are measured and linked. Everything else is marked as a plan or an estimate.

## The problem, in one paragraph

When a service breaks at night, one on-call engineer reads logs, guesses a cause, finds the runbook and decides
on a fix, usually alone and under pressure. The slow part is not typing the fix. It is getting from an alert to
a diagnosis someone trusts. Tools that only summarise the alert do not shorten that, and tools that act on
their own are not allowed near production. This project sits between the two: agents do the investigation and
draft the fix, code decides what is allowed, and a person approves.

## What exists today (all in this repository, all tested)

| Capability | State |
|---|---|
| Five-agent pipeline with a deterministic policy engine and a human gate | Built. 56 of 60 real-model runs passed over 30 scenarios; 22 of 22 injection runs after the fixes ([README](../README.md#eval-results)) |
| Agents inspect a really broken service with read-only tools, and the fix is proven by health checks | Built. 18 of 18 live services recovered in the eval |
| Inputs: paste, API, Prometheus Alertmanager webhook, MCP server for other agents | Built |
| Outputs: Slack card for the pending plan, Slack message for the decision and result, OpenTelemetry trace, postmortem draft | Built |
| Storage: SQLite, or Postgres shared by every instance | Built, Postgres path tested in CI |
| Who approved: approver tokens, two-person rule for irreversible plans, keyed tamper-evident audit log | Built |
| Running the fix: live HTTP target, sandbox, kubectl runner (dry run by default) | Built. kubectl runner tested on every push in a kind cluster with the least-privilege Role in [deploy/rbac.yaml](../deploy/rbac.yaml); not yet on a team's cluster |
| Autonomy: opt-in autopilot for reversible, reviewed, high-confidence plans, rolled back if the fix does not hold | Built and tested (`tests/test_autopilot.py`, including a 3,000-plan property test) |
| Supply chain: four runtime dependencies, lint, dependency audit, Dependabot, eval gate in CI | Built |

## Next 30 days: one design partner

Goal: one team runs this beside their on-call for a month, on staging, and we learn whether the plans are right.

1. Run the kubectl runner against the partner's staging cluster in dry-run mode with the Role in
   [deploy/rbac.yaml](../deploy/rbac.yaml). Exit test: twenty approved plans validated by the API server with no rejected
   command.
2. Replay the team's last 50 real incidents through the pipeline and score them the same way the eval does.
   A first step is done: 10 windows of public Loghub logs passed 10 of 10 behaviour checks on the real model.
   A partner's incidents with known root causes are still the stronger proof.
3. Load the team's own runbooks (the retriever already searches and cites user runbooks).
4. Measure two numbers and publish them whatever they are: how often the first plan matches what the engineer
   actually did, and minutes from alert to an approved plan.

## Next 90 days: what a second and third team need

- PagerDuty and Opsgenie as an input and as a runner for `page_oncall`, and a feature-flag service runner.
  Each is one class behind the existing three-method `Runner` interface.
- Single sign-on in place of approver tokens. The check lives in one function (`identify` in `main.py`).
- Per-team runbooks, catalogs and approval rights. Today there is one catalog for everyone.
- A queue between the web tier and the workers, so a burst of alerts does not hold HTTP requests open.
- A vector database once a team has thousands of runbooks. Today's hybrid search holds the index in memory.

## Later

- Learning the action catalog from a team's history, with every new action reviewed by a person before it is
  allowed.
- Fix suggestions that span services (today each incident is one service).
- A hosted version with data residency options.

## What it costs to run

Measured on the eval: a median of 7 model calls and about $0.004 per incident on Gemini Flash-Lite list prices,
with a median of 22 seconds from input to a plan waiting for approval. At 1,000 incidents a month that is about
$4 of model spend. The app itself is one small container or a serverless function plus a small Postgres. The
model is behind a provider chain, so a team can point it at the provider their company already allows.

## Who would pay, and for what (a plan, not a result)

The buyer is the engineering manager who owns on-call for a product team of 20 to 200 engineers. The value to
them is fewer minutes of outage and fewer engineers woken for incidents that have a known runbook. The honest
way to price it is per service monitored, with a free tier for one team, because the cost to serve is close to
zero and the value grows with the number of services. No customer has been asked yet. The design-partner month
above is how that gets tested.

## Risks we already know about

- **Synthetic proof.** Every scenario and runbook here was written for this project, apart from 10 windows of public Loghub logs. Real incident history is
  the first thing to get.
- **A wrong but allowed action.** The catalog stops dangerous actions, not mistaken ones. The human gate, the
  per-step checks, the rollback and the watch window are the defence, and the two-person rule covers
  irreversible steps.
- **Model drift.** A provider can change a model under us. The eval gate runs on every commit on the mock, and
  the real-model eval is one command, so a regression shows up as a number.
