"""Best-effort notifications: stdout always, Slack if a webhook is configured. Never raises."""
from __future__ import annotations

import json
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
