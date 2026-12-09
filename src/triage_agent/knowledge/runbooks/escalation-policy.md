# Escalation policy
tags: sev1, outage, escalation, on-call, page, incident commander

- sev1 (customer-facing outage or data loss): `page_oncall` immediately, open an incident channel, name an incident commander.
- sev2 (major degradation): `page_oncall` for the owning team within 15 minutes.
- sev3/sev4: ticket, handle in business hours.
- Any action marked high risk needs a named human approver and a written rollback step.
- Never run destructive commands (data deletion, dropping tables, force pushes) from an automated proposal.
