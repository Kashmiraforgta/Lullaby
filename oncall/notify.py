"""Best-effort notifications: stdout always, Slack if a webhook is configured. Never raises."""
from __future__ import annotations

import json
import os
import urllib.request


def notify(settings, text: str) -> None:
    print(f"[notify] {text}", flush=True)
    if not settings.slack_webhook_url:
        return
    try:
        req = urllib.request.Request(
            settings.slack_webhook_url,
            data=json.dumps({"text": text}).encode(),
            headers={"Content-Type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=5).read()
    except Exception as exc:  # noqa: BLE001
        print(f"[notify] slack delivery failed: {exc}", flush=True)


def notify_diagnosis(settings, incident_id: int, diagnosis: dict) -> None:
    """Post block-kit message with Approve/Reject buttons when bot token is configured."""
    action = diagnosis["recommended_action"]
    text = (f"Incident #{incident_id}: {diagnosis.get('summary') or diagnosis['root_cause']} "
            f"Proposed: {action['name']} (confidence {diagnosis['confidence']:.0%}).")
    print(f"[notify] {text}", flush=True)
    # Try rich Slack interactive message; fall back to plain webhook or stdout
    bot_token = os.environ.get("SLACK_BOT_TOKEN", "")
    if bot_token or settings.slack_webhook_url:
        try:
            from oncall.slack import post_diagnosis  # noqa: PLC0415
            post_diagnosis(settings, incident_id, diagnosis)
        except Exception as exc:  # noqa: BLE001
            print(f"[notify] slack interactive post failed: {exc}", flush=True)
            notify(settings, text)  # plain fallback
