"""ChatOps: post an incident card to Slack when a plan is waiting for a human.

Set SLACK_WEBHOOK_URL (a Slack incoming webhook) and, for the review link, PUBLIC_URL. The card carries the
diagnosis, the evidence, the plan and a link to the approval page. It carries no approve button on purpose:
approval happens on the page, behind the same human gate as everything else. A failed post never fails the run.
"""
from __future__ import annotations

import os
from typing import Any


def slack_card(inc: dict[str, Any], base_url: str = "") -> dict[str, Any]:
    st = inc.get("state", {})
    a = st.get("results", {}).get("log_analyst", {})
    p = st.get("proposal", {})
    steps = "\n".join(f"{i}. `{x.get('action')}` {x.get('params') or ''}" for i, x in enumerate(p.get("actions", []), 1))
    evidence = "\n".join(f"> {line[:180]}" for line in a.get("evidence", [])[:3])
    blocks: list[dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": f"{a.get('severity', '?').upper()} · {a.get('service', 'unknown')} · {a.get('error_type', '')}"[:150]}},
        {"type": "section", "text": {"type": "mrkdwn", "text": f"*Probable cause* ({round(float(a.get('confidence', 0)) * 100)}% confident)\n{a.get('probable_cause', '')}"[:2900]}},
    ]
    if evidence:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"*Evidence*\n{evidence}"[:2900]}})
    if steps:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"*Proposed plan* (policy-checked, nothing has run)\n{steps}"[:2900]}})
    if base_url:
        blocks.append({"type": "actions", "elements": [{"type": "button", "style": "primary", "url": f"{base_url}/?incident={inc['id']}",
                                                         "text": {"type": "plain_text", "text": "Review and approve"}}]})
    return {"text": f"Incident {inc['id']}: {a.get('error_type', '')} on {a.get('service', 'unknown')} is waiting for approval", "blocks": blocks}


def notify_slack(inc: dict[str, Any]) -> bool:
    url = os.environ.get("SLACK_WEBHOOK_URL", "")
    if not url.startswith("https://hooks.slack.com/") or inc.get("status") not in ("awaiting_approval", "escalated"):
        return False
    try:
        import httpx

        base = os.environ.get("PUBLIC_URL", "").rstrip("/")
        return httpx.post(url, json=slack_card(inc, base), timeout=3.0).status_code == 200
    except Exception:  # Slack being down must never take incident response down with it
        return False
