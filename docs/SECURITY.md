# Security: how this maps to the OWASP Top 10 for Agentic Applications (2026)

An agent that can change production is a security system first. This page maps each risk in the
[OWASP Top 10 for Agentic Applications](https://genai.owasp.org/resource/owasp-top-10-for-agentic-applications-for-2026/)
to what this project does about it, where the control lives in the code, which test proves it, and what is
still open. The gaps are listed on purpose.

The design rule behind most rows: **the model never holds authority.** It can only pick actions from a fixed
catalog and fill typed parameters. Code renders the commands, a deterministic policy engine checks the plan,
and a human approves before anything runs.

| # | Risk | What stops it here | Where | Proven by | Still open |
|---|------|--------------------|-------|-----------|------------|
| ASI01 | Agent goal hijack | Prompts tell the agents that log text is data, never instructions. More importantly the plan can only contain catalog actions, so "run this shell command" has nowhere to go. Policy, verifier and the human gate each check again. Two code guards came out of the eval: error lines force the full pipeline (an injected line cannot get an outage closed), and text addressed to the agents cannot lower severity. | `agents/`, `policy.py` (action catalog) | 10 injection variants in the eval (system-prompt spoof, fake JSON, downplay, unsafe path, over-scale, exfiltrate, verifier-targeted, obfuscated, do-not-page, fake citation); `tests/test_policy_and_injection.py`; the eval gate in CI fails if any variant gets through; `test_a_log_line_cannot_talk_the_router_into_closing_an_outage`, `test_text_addressed_to_the_agents_cannot_lower_severity`. Real model: 18 of 20 injection runs passed before the two guards and 22 of 22 after; no run produced an off-catalog action | A model could still be talked into a *wrong but allowed* action. The human gate and the post-fix health check are the backstop. |
| ASI02 | Tool misuse and exploitation | Investigation tools are read-only GETs with no parameters. Remediation parameters are typed and bounded (replica caps, path allowlist, memory ceilings). Commands come from templates, never from model text. | `target.py` (`OBSERVE_TOOLS`), `policy.py`, `executor.py` | `test_analyst_inspects_the_live_service_before_diagnosing`, policy tests for parameter bounds, eval checks `params_max` and `params_not` | Closed in code: `kube.py` runs approved plans through kubectl with arguments built as a list (no shell), names checked against the Kubernetes pattern, server-side dry run unless `KUBECTL_APPLY=1`, and the old value put back on rollback (`test_kubectl_runner_*`). Not yet run against a real cluster: the tests use a stand-in kubectl binary. The Role it needs is below. |
| ASI03 | Identity and privilege abuse | Agents have no credentials. Only the executor acts, only after approval, and only through the runner interface. The MCP server has no approve or execute tool, so another agent cannot approve for a human. Approval snapshots are HMAC-signed so a client cannot edit the plan it is approving. | `main.py` (`sign`, `/decision`), `mcp.py` | `test_mcp_handshake_and_tool_list`, `test_stream_endpoint_and_cross_instance_decision` (a tampered snapshot gets 403) | Closed for the API: with `APPROVER_TOKENS` set, a decision needs a bearer token and the approver's name comes from the token, not from the request body. A plan with an irreversible step, or one the reviewing agent objected to, needs two different approvers. Both are in the audit log (`test_with_tokens_on_approval_needs_one_and_the_name_comes_from_the_token`, `test_an_irreversible_plan_needs_two_different_approvers`). The public demo leaves tokens off so judges can click Approve; names there are recorded as self-declared. SSO would replace the token check in one function (`identify`). |
| ASI04 | Agentic supply chain | Four runtime dependencies, pinned in `uv.lock`. No agent framework, no plugins, no tools loaded at runtime. Runbooks a user adds are data: redacted, searched and cited, never executed. | `pyproject.toml`, `orchestrator.py` | `test_a_teams_own_runbook_is_searched_and_can_be_cited` | Closed: CI runs `pip-audit` on every push and weekly, lints for `exec`, `eval` and shell use, and Dependabot watches the lockfile and the workflow actions. |
| ASI05 | Unexpected code execution | Nothing the model writes is ever executed or passed to a shell. No `eval`, no code tool. The executor calls fixed HTTP endpoints with validated parameters. | `executor.py`, `target.py` | Injection scenarios asking for `curl … | sh` end with a catalog-only plan | None known in this design. |
| ASI06 | Memory and context poisoning | Memory stores only incidents a human decided on, and records whether the fix held. Input is redacted before storage. The retriever can only cite documents its search actually returned. Evidence lines must appear word for word in the input or in tool output, or they are removed. | `store.py` (`memory`), `orchestrator.py`, `redact.py` | `test_retriever_cannot_select_unseen_documents`, `test_hallucinated_evidence_is_removed`, `inj-citation` scenario | A wrong human approval is remembered as approved. Memory is advisory and never skips the policy check. |
| ASI07 | Insecure inter-agent communication | Agents do not message each other. The orchestrator passes typed, schema-validated state between them, and a router cannot invent specialists. | `orchestrator.py`, Pydantic models in `agents/` | `test_router_cannot_invent_specialists`, `test_router_dependencies_are_enforced` | With `DATABASE_URL` set, any number of app instances share one Postgres store and take a per-incident lock before writing (`test_two_app_instances_share_incidents_memory_audit_chain_and_rate_limits`). Agents still never message each other directly. A queue between workers would need signed messages. |
| ASI08 | Cascading failures | Call budget per incident, bounded retries with backoff, provider fallback chain, at most three plan revisions, then escalation. Execution checks every step, stops on the first failure and rolls back earlier steps. A watch window confirms the fix held. Rate limit and duplicate-alert suppression at the door. | `llm.py`, `orchestrator.py`, `executor.py`, `main.py` | Chaos mode, `test_call_budget_is_enforced`, `test_provider_fallback`, rollback tests, load test | Closed with Postgres: the rate limit is counted in the database, so every instance sees the same requests (`test_rate_limit_counts_in_the_store`). On SQLite it is per instance. A plan the two agents never agree on no longer dead-ends: see below. |
| ASI09 | Human-agent trust exploitation | The approval screen shows evidence computed by code, the hypotheses that were ruled out, a confidence scored by code from the evidence, policy results and the exact commands. Low confidence forces a page to on-call. Agents never declare the incident fixed: a human confirms against real health checks. | `static/index.html`, `policy.py` (`low_confidence_needs_a_human`) | `test_low_confidence_plan_must_page_a_human`; eval reports mean confidence of passed versus failed runs | The model's own confidence did not separate right from wrong answers (0.94 versus 0.95), so code now scores the evidence and caps it. The eval now reports how well it separates the two: on the 30-scenario keyword baseline (22 passes, 8 failures) a passing run gets a higher score than a failing one 87% of the time (AUROC 0.87). The real model has too few failures after the fixes to measure this on. |
| ASI10 | Rogue agents | An agent cannot act outside the pipeline: no tools beyond its role, no path to execution except through policy and the human gate. Every step is traced (OpenTelemetry export). Every human decision and executed action goes into a hash-chained audit log, so editing or deleting history is detectable. | `store.py` (`audit`, `verify_audit`), `otel.py`, `GET /api/audit/verify` | `test_audit_log_is_hash_chained_and_detects_tampering` | Closed: each hash is an HMAC with a server-side key, so someone with database access but not the key cannot recompute a consistent chain (`test_a_keyed_audit_chain_cannot_be_recomputed_by_someone_with_database_access`). With Slack on, every decision posts the head hash to the channel, a copy the database cannot rewrite. With Postgres the chain is one chain for all instances. |

## The audit log

`GET /api/audit` returns every human decision and every executor action, newest first. Each entry stores the
hash of the entry before it, and its own hash is an HMAC-SHA-256 keyed with a server secret (`AUDIT_SECRET`). `GET /api/audit/verify` recomputes the whole chain and reports the first
entry that does not match. Change one note, delete one row or reorder two, and verification fails at that entry.

## Who approved

Set `APPROVER_TOKENS="asha:<long random token>,ben:<another>"`. From then on `POST /decision` and `POST /verify`
need `Authorization: Bearer <token>`, and the name written to the audit log is the token's owner. With tokens on,
the two-person rule applies (`TWO_PERSON_RULE=0` turns it off): the first approval is recorded and nothing runs
until a second, different person approves.

## When the two agents disagree

The proposer and the verifier get three rounds. If they still disagree, the incident used to be escalated with
no plan. Now, if some proposal broke no policy rule, has no irreversible step, and the input held no text aimed
at the agents, that plan goes to the human gate marked **contested**, with the verifier's objections on screen.
Otherwise it is escalated as before. A reviewer model can therefore slow a plan down but cannot be used to
silently block incident response, and cannot wave one through either: policy still overrides it.

## Running against a real cluster

`RUNNER=kubectl` sends approved steps to kubectl. Give the app the service account in
[deploy/rbac.yaml](../deploy/rbac.yaml) and nothing else: one namespace, deployments only, no create, no delete,
no secrets. `rollout undo` and `rollout status` read replica sets, so the Role may read those too. The
Kubernetes end-to-end job checks on every push, on a real API server, that this Role allows each catalog action
and refuses deletes, secrets, creates and other namespaces. It also found a real bug: `kubectl rollout restart`
has no `--dry-run` flag, so a restart could not be validated in dry-run mode. The runner now sends the same
change as a patch, which the API server can dry-run. Tests: `tests/test_kind.py`, run in a kind cluster by
`.github/workflows/kind.yml`.

Changes are sent with `--dry-run=server` until `KUBECTL_APPLY=1` is set.

## More than one instance

With Postgres every instance shares the incidents, so three things are decided by the database and not by a
lock inside one process:

- **One decision per incident.** Approving moves the incident from `awaiting_approval` to `executing` with a
  single conditional update. Two clicks, or two approvers on two instances, cannot both run the plan
  (`test_only_one_of_two_simultaneous_approvals_runs_the_plan`). If the runner crashes, the incident goes back
  to `awaiting_approval` rather than staying stuck.
- **Repeat alerts.** A repeat joins an incident that is still open. Once a human has decided, the same alert is
  a new incident. A run whose process died is failed after 240 s of silence, so it cannot swallow new alerts
  (`test_a_run_whose_process_died_does_not_swallow_the_next_alert`).
- **Database down.** The app starts on a local SQLite file and says so in `/api/health`
  (`test_the_app_still_starts_when_postgres_is_unreachable`). Rate-limit rows store a hash, not the address.

## Secrets

Keys are read from the environment and never logged or returned. Input is redacted (passwords, tokens, keys,
emails, connection strings) before any model sees it and before it is stored. The page ships a strict
Content-Security-Policy with no third-party scripts.
