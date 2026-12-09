# Improvement plan (December 2026)

What the current research on AI SRE agents says, where this project stood against it, and what we changed.
Each item lists the evidence behind it, the change, and how it is tested.

## What the research says

1. **Agents do best when they can see the evidence directly.** In *Free to Look, Free to Reason* (Bi & Zhang,
   arXiv 2610.35767), simple harnesses scored 65–77% top-1 accuracy on 90 RCA cases (one model call over an
   evidence package, a SQL agent, or a coding agent). Five published hand-built RCA agents scored 16–53% on the
   same cases, and non-LLM methods 6–39%. Structure the *evidence*, not the reasoning.
2. **Agents declare victory too early.** Incident-Arena (arXiv 2610.00648) found that the largest failure class
   was a repair that held when the agent declared it done but not after a restart or the next trigger. Other
   classes were never finishing and changing things outside the permitted list. The IBM/Berkeley ITBench + MAST
   analysis also finds agents "declare victory" without checking ground truth.
3. **Real RCA is still hard, so measure it honestly.** OpenRCA (ICLR 2025): the best agent solved 11% of cases.
   2026 benchmarks (OpenRCA 2.0, Cloud-OpsBench, SRE-Marathon) report exact root cause in roughly 20–25% of
   realistic cases. They recommend reproducible scenarios, repeated runs, and judging against what senior SREs
   concluded.
4. **Agent observability is converging on OpenTelemetry.** The GenAI semantic conventions (still in Development
   status) describe an `invoke_agent` span, child `chat` spans and `execute_tool` spans with `gen_ai.*`
   attributes, and they advise keeping secrets and personal data out of spans.
5. **Judges see dozens of demos.** They reward a working live demo, measured quality (hallucination and failure
   rates, not adjectives), and a first minute that makes the value obvious.

## Where we stood

| Area | Before | Gap |
|---|---|---|
| Evidence | The analyst read the raw log text | On long noisy logs the signal (deploy event, first error, error counts) is buried |
| Fix verification | Plans had rollbacks but no success check | An approved plan said nothing about how to confirm it worked, which is the top failure mode above |
| Eval | 8 scenarios, one run each, outcome checks | No hard cases (red herrings, cascades), no repeat-run reliability, no hallucination rate |
| Observability | Custom trace events | Not exportable to standard tools |
| Inputs | Pasted text and an API | Real teams receive alerts from Alertmanager or PagerDuty webhooks |
| Engineering | Tests run locally | No CI |

## Changes

### 1. Evidence package (from finding 1)
`digest.py` builds a deterministic summary of the input before any agent runs:
- counts by level and by service
- first and last timestamps
- the first error line
- change events (deploys, rollouts, config changes, scaling)
- top repeated messages
- HTTP status counts
- exception types

The analyst and the proposer get it next to the raw text. The UI shows it as an "Evidence package" card. No model
is involved, so it costs nothing and cannot hallucinate.
*Tests:* digest extraction, and a noisy log where the deploy line is buried in 200 lines of noise.

### 2. Success criteria and verification steps (from finding 2)
- Every catalog action now has a **verify template**, for example
  `kubectl rollout status deployment/{service} --timeout=120s` or `openssl s_client … | openssl x509 -noout -enddate`.
- The proposer must state **success criteria**: observable signals that show the fix worked, such as
  "no 'too many connections' errors for 10 minutes".
- The policy engine blocks a remediation plan with no success criteria.
- After approval, the dry run renders each step's verification command from the template, and the incident
  shows "verification pending" until a human confirms the checks. The postmortem lists the checks.

*Tests:* the policy blocks a plan with no criteria, verify commands come only from templates, and the
approval flow includes verification steps.

### 3. A harder eval with reliability metrics (from finding 3)
- 8 → 14 scenarios. The new ones:
  - a red-herring log where a noisy warning is not the cause
  - a cascade where the API fails because the database is down
  - a third-party 429 rate limit
  - a config-change crash loop
  - a certificate warning that is not yet expired (sev3, not an outage)
  - a queue backlog
- `run_eval.py --repeat k` runs each scenario k times and reports pass^k (passes on every run) and pass rate.
- It also reports hallucinated-evidence rate, first-round policy violation rate, median latency and cost.
- Results go to `eval_results.json` and are rendered as a table in the README.

### 4. OpenTelemetry export (from finding 4)
`GET /api/incidents/{id}/otel` returns the run as OTLP/JSON. The root span is `invoke_agent triage`, with `chat`
spans per model call (`gen_ai.operation.name`, `gen_ai.provider.name`, `gen_ai.usage.input_tokens` and
`gen_ai.usage.output_tokens`). There is an `execute_tool` span per retriever search, and guardrail hits, retries
and fallbacks become span events. Spans carry only the redacted input, and prompts are not exported.
*Test:* span tree shape and attributes.

### 5. Alertmanager webhook (from "real inputs")
`POST /api/webhooks/alertmanager` accepts the standard Alertmanager payload and turns firing alerts into an
incident input (labels, annotations, startsAt). It runs in the background and goes through the same dedupe.
*Test:* payload in, incident created, resolved-only payloads ignored.

### 6. CI
GitHub Actions runs `uv sync` and `pytest` on every push, and the README shows the badge.

## Not doing (and why)
- **Real execution against a cluster.** It is out of scope for a hackathon and unsafe on a public demo; the
  executor interface is where a runner would plug in.
- **An LLM judge for root-cause wording.** With 14 hand-labelled scenarios, mechanical checks are more
  trustworthy than a second model's opinion. An LLM judge makes sense at hundreds of cases.
- **A framework rewrite (LangGraph, CrewAI).** Finding 1 argues against more orchestration machinery. The
  hand-written loop stays readable in one file.

## Sources
- Bi & Zhang, *Free to Look, Free to Reason: Simple LLM Harnesses Outdiagnose Hand-Crafted Root Cause Analysis Agents*, arXiv 2610.35767
- Fu et al., *Incident-Arena: Getting agents to the last nine of reliability*, arXiv 2610.00648
- IBM Research & UC Berkeley, *Diagnosing why enterprise agents fail with IT-Bench and MAST*, huggingface.co/blog/ibm-research/itbenchandmast
- Xu et al., *OpenRCA*, ICLR 2025
- *Cloud-OpsBench*, arXiv 2603.00468; *SRE-Marathon*, arXiv 2609.33023
- OpenTelemetry, *AI Agent Observability: Evolving Standards and Best Practices*, opentelemetry.io/blog/2025/ai-agent-observability
