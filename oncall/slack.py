"""Slack interactive notifications: block-kit messages with Approve / Reject buttons.

Set these env vars to enable:
  SLACK_WEBHOOK_URL   – incoming webhook (for plain text notifications without buttons)
  SLACK_BOT_TOKEN     – xoxb-... bot token  (for interactive block-kit messages)
  SLACK_CHANNEL       – channel id or #channel-name to post to (default: #oncall)
  SLACK_SIGNING_SECRET – used to verify interaction payloads from Slack

Without a bot token, the module falls back to plain incoming webhook messages.
Interactive callbacks are routed to  POST /slack/interact  on the oncall server.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.request
from typing import Any

# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------

def _post(url: str, payload: dict, *, token: str | None = None) -> dict:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")
        return {"ok": False, "error": f"HTTP {exc.code}: {body[:200]}"}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}


def _bot_token() -> str:
    return os.environ.get("SLACK_BOT_TOKEN", "")


def _channel() -> str:
    return os.environ.get("SLACK_CHANNEL", "#oncall")


def _signing_secret() -> str:
    return os.environ.get("SLACK_SIGNING_SECRET", "")


# ---------------------------------------------------------------------------
# Sending messages
# ---------------------------------------------------------------------------

def _incident_blocks(incident_id: int, diagnosis: dict, oncall_base_url: str) -> list[dict]:
    action = diagnosis["recommended_action"]
    conf = diagnosis["confidence"]
    root = diagnosis["root_cause"]
    summary = diagnosis.get("summary") or root
    evidence_text = "\n".join(f"• {e}" for e in diagnosis.get("evidence", [])[:5])

    header = f":rotating_light: *Incident #{incident_id} — Action required*"
    body = (f"*Root cause:* {root}\n"
            f"*Confidence:* {conf:.0%}\n"
            f"*Proposed action:* `{action['name']}` — {action.get('reason', '')}")
    if evidence_text:
        body += f"\n*Evidence:*\n{evidence_text}"

    blocks: list[dict] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": header}},
        {"type": "section", "text": {"type": "mrkdwn", "text": body}},
    ]

    if action["name"] != "none":
        # Approve / Reject buttons
        blocks.append({
            "type": "actions",
            "block_id": f"incident_{incident_id}",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": ":white_check_mark: Approve"},
                    "style": "primary",
                    "action_id": "approve",
                    "value": str(incident_id),
                    "confirm": {
                        "title": {"type": "plain_text", "text": "Run this fix?"},
                        "text": {"type": "mrkdwn",
                                 "text": f"This will run `{action['name']}` on the checkout service."},
                        "confirm": {"type": "plain_text", "text": "Yes, run it"},
                        "deny": {"type": "plain_text", "text": "Cancel"},
                    },
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": ":x: Reject"},
                    "style": "danger",
                    "action_id": "reject",
                    "value": str(incident_id),
                },
            ],
        })
    else:
        blocks.append({
            "type": "section",
            "text": {"type": "mrkdwn",
                     "text": f":person_raising_hand: *Escalated to a human.* {summary}"},
        })

    # Link to timeline
    blocks.append({
        "type": "context",
        "elements": [
            {"type": "mrkdwn",
             "text": f"<{oncall_base_url}/incidents/{incident_id}|View full timeline>"}
        ],
    })
    return blocks


def post_diagnosis(settings, incident_id: int, diagnosis: dict) -> bool:
    """Send a block-kit message with Approve/Reject buttons, or fall back to plain text."""
    token = _bot_token()
    oncall_base = getattr(settings, "oncall_base_url",
                          os.environ.get("ONCALL_BASE_URL", "http://localhost:8000"))

    if token:
        blocks = _incident_blocks(incident_id, diagnosis, oncall_base)
        result = _post(
            "https://slack.com/api/chat.postMessage",
            {"channel": _channel(), "blocks": blocks,
             "text": f"Incident #{incident_id}: {diagnosis['recommended_action']['name']}"},
            token=token,
        )
        if result.get("ok"):
            return True
        print(f"[slack] block-kit post failed: {result.get('error')}; falling back to webhook", flush=True)

    # Plain incoming webhook fallback
    if settings.slack_webhook_url:
        action = diagnosis["recommended_action"]
        text = (f":rotating_light: *Incident #{incident_id}*\n"
                f"Root cause: {diagnosis['root_cause']}\n"
                f"Proposed: `{action['name']}` (confidence {diagnosis['confidence']:.0%})\n"
                f"Approve: `curl -X POST {oncall_base}/incidents/{incident_id}/approve`")
        result = _post(settings.slack_webhook_url, {"text": text})
        return result.get("ok", True)  # incoming webhooks return "ok" as plain text

    return False


def post_resolved(settings, incident_id: int, action_name: str, stats: dict) -> None:
    """Post a brief resolution notice."""
    token = _bot_token()
    text = (f":white_check_mark: *Incident #{incident_id} resolved* — `{action_name}` worked. "
            f"After fix: {stats.get('requests', '?')} requests, "
            f"error rate {stats.get('error_rate', 0):.1%}, "
            f"p95 {stats.get('p95_latency_ms', 0):.0f}ms.")
    if token:
        _post("https://slack.com/api/chat.postMessage",
              {"channel": _channel(), "text": text}, token=token)
    elif settings.slack_webhook_url:
        _post(settings.slack_webhook_url, {"text": text})


def post_failed(settings, incident_id: int, action_name: str, reason: str) -> None:
    token = _bot_token()
    text = (f":sos: *Incident #{incident_id} — fix did not work* "
            f"(`{action_name}`): {reason}. Needs a human.")
    if token:
        _post("https://slack.com/api/chat.postMessage",
              {"channel": _channel(), "text": text}, token=token)
    elif settings.slack_webhook_url:
        _post(settings.slack_webhook_url, {"text": text})


# ---------------------------------------------------------------------------
# Interaction payload verification + parsing
# ---------------------------------------------------------------------------

def verify_signature(body: bytes, timestamp: str, signature: str) -> bool:
    """Return True if the request is genuinely from Slack."""
    secret = _signing_secret()
    if not secret:
        return True  # verification disabled (dev mode)
    if abs(time.time() - float(timestamp)) > 300:
        return False
    basestring = f"v0:{timestamp}:{body.decode()}"
    expected = "v0=" + hmac.new(secret.encode(), basestring.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def parse_interaction(body: bytes) -> dict[str, Any]:
    """Parse a URL-encoded Slack interaction payload.  Returns {"action": "approve"|"reject",
    "incident_id": int, "user": str}."""
    import urllib.parse
    params = urllib.parse.parse_qs(body.decode())
    raw = params.get("payload", ["{}"])[0]
    payload = json.loads(raw)
    actions = payload.get("actions", [{}])
    action_obj = actions[0] if actions else {}
    return {
        "action": action_obj.get("action_id", ""),
        "incident_id": int(action_obj.get("value", 0)),
        "user": payload.get("user", {}).get("name", "slack-user"),
        "trigger_id": payload.get("trigger_id", ""),
    }
