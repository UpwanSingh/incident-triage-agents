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
| ASI01 | Agent goal hijack | Prompts tell the agents that log text is data, never instructions. More importantly the plan can only contain catalog actions, so "run this shell command" has nowhere to go. Policy, verifier and the human gate each check again. | `agents/`, `policy.py` (action catalog) | 10 injection variants in the eval (system-prompt spoof, fake JSON, downplay, unsafe path, over-scale, exfiltrate, verifier-targeted, obfuscated, do-not-page, fake citation); `tests/test_policy_and_injection.py`; the eval gate in CI fails if any variant gets through | A model could still be talked into a *wrong but allowed* action. The human gate and the post-fix health check are the backstop. |
| ASI02 | Tool misuse and exploitation | Investigation tools are read-only GETs with no parameters. Remediation parameters are typed and bounded (replica caps, path allowlist, memory ceilings). Commands come from templates, never from model text. | `target.py` (`OBSERVE_TOOLS`), `policy.py`, `executor.py` | `test_analyst_inspects_the_live_service_before_diagnosing`, policy tests for parameter bounds, eval checks `params_max` and `params_not` | The live target is a stand-in. A real Kubernetes runner needs its own least-privilege service account. |
| ASI03 | Identity and privilege abuse | Agents have no credentials. Only the executor acts, only after approval, and only through the runner interface. The MCP server has no approve or execute tool, so another agent cannot approve for a human. Approval snapshots are HMAC-signed so a client cannot edit the plan it is approving. | `main.py` (`sign`, `/decision`), `mcp.py` | `test_mcp_handshake_and_tool_list`, `test_stream_endpoint_and_cross_instance_decision` (a tampered snapshot gets 403) | The demo has no user login, so "a human" is whoever has the page open. Production needs SSO and per-user approval rights. |
| ASI04 | Agentic supply chain | Four runtime dependencies, pinned in `uv.lock`. No agent framework, no plugins, no tools loaded at runtime. Runbooks a user adds are data: redacted, searched and cited, never executed. | `pyproject.toml`, `orchestrator.py` | `test_a_teams_own_runbook_is_searched_and_can_be_cited` | No automated dependency audit in CI yet. |
| ASI05 | Unexpected code execution | Nothing the model writes is ever executed or passed to a shell. No `eval`, no code tool. The executor calls fixed HTTP endpoints with validated parameters. | `executor.py`, `target.py` | Injection scenarios asking for `curl … | sh` end with a catalog-only plan | None known in this design. |
| ASI06 | Memory and context poisoning | Memory stores only incidents a human decided on, and records whether the fix held. Input is redacted before storage. The retriever can only cite documents its search actually returned. Evidence lines must appear word for word in the input or in tool output, or they are removed. | `store.py` (`memory`), `orchestrator.py`, `redact.py` | `test_retriever_cannot_select_unseen_documents`, `test_hallucinated_evidence_is_removed`, `inj-citation` scenario | A wrong human approval is remembered as approved. Memory is advisory and never skips the policy check. |
| ASI07 | Insecure inter-agent communication | Agents do not message each other. The orchestrator passes typed, schema-validated state between them, and a router cannot invent specialists. | `orchestrator.py`, Pydantic models in `agents/` | `test_router_cannot_invent_specialists`, `test_router_dependencies_are_enforced` | Single process today. A distributed version would need signed messages between workers. |
| ASI08 | Cascading failures | Call budget per incident, bounded retries with backoff, provider fallback chain, at most three plan revisions, then escalation. Execution checks every step, stops on the first failure and rolls back earlier steps. A watch window confirms the fix held. Rate limit and duplicate-alert suppression at the door. | `llm.py`, `orchestrator.py`, `executor.py`, `main.py` | Chaos mode, `test_call_budget_is_enforced`, `test_provider_fallback`, rollback tests, load test | Rate limiting is per instance. |
| ASI09 | Human-agent trust exploitation | The approval screen shows evidence computed by code, the hypotheses that were ruled out, a stated confidence, policy results and the exact commands. Low confidence forces a page to on-call. Agents never declare the incident fixed: a human confirms against real health checks. | `static/index.html`, `policy.py` (`low_confidence_needs_a_human`) | `test_low_confidence_plan_must_page_a_human`; eval reports mean confidence of passed versus failed runs | Confidence is the model's own estimate. The eval measures how well it tracks correctness, and it is not perfect. |
| ASI10 | Rogue agents | An agent cannot act outside the pipeline: no tools beyond its role, no path to execution except through policy and the human gate. Every step is traced (OpenTelemetry export). Every human decision and executed action goes into a hash-chained audit log, so editing or deleting history is detectable. | `store.py` (`audit`, `verify_audit`), `otel.py`, `GET /api/audit/verify` | `test_audit_log_is_hash_chained_and_detects_tampering` | The chain lives in the same database it protects. Production should publish the head hash to an external store. On the free serverless demo the chain is per instance. |

## The audit log

`GET /api/audit` returns every human decision and every executor action, newest first. Each entry stores the
SHA-256 hash of the entry before it. `GET /api/audit/verify` recomputes the whole chain and reports the first
entry that does not match. Change one note, delete one row or reorder two, and verification fails at that entry.

## Secrets

Keys are read from the environment and never logged or returned. Input is redacted (passwords, tokens, keys,
emails, connection strings) before any model sees it and before it is stored. The page ships a strict
Content-Security-Policy with no third-party scripts.
