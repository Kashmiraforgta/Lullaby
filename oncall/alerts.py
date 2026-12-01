"""Normalize incoming webhook payloads (simple JSON or Alertmanager) into alert dicts."""
from __future__ import annotations

from typing import Any

SEVERITIES = {"info", "warning", "critical"}


def _build(alert_id: Any, service: Any, alertname: Any, severity: Any, summary: Any, labels: Any) -> dict:
    for name, value in (("service", service), ("alertname", alertname)):
        if not isinstance(value, str) or not value.strip() or len(value) > 200:
            raise ValueError(f"'{name}' is required (non-empty string, max 200 chars)")
    severity = str(severity or "warning").lower()
    if severity not in SEVERITIES:
        severity = "warning"
    clean_labels = {str(k)[:100]: str(v)[:300] for k, v in (labels or {}).items()} if isinstance(labels, dict) else {}
    return {
        "alert_id": str(alert_id) if alert_id else None,
        "service": service.strip(),
        "alertname": alertname.strip(),
        "severity": severity,
        "summary": str(summary or "")[:1000],
        "labels": clean_labels,
    }


def normalize(payload: Any) -> list[dict]:
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")
    if isinstance(payload.get("alerts"), list):  # Alertmanager webhook format
        out = []
        for a in payload["alerts"]:
            if not isinstance(a, dict):
                raise ValueError("each item in 'alerts' must be an object")
            if a.get("status") == "resolved":
                continue
            labels = a.get("labels") or {}
            ann = a.get("annotations") or {}
            fp = a.get("fingerprint")
            alert_id = f"{fp}:{a.get('startsAt', '')}" if fp else None  # startsAt so a re-fire is a new alert
            out.append(
                _build(
                    alert_id,
                    labels.get("service") or labels.get("job"),
                    labels.get("alertname"),
                    labels.get("severity"),
                    ann.get("summary") or ann.get("description"),
                    labels,
                )
            )
        return out
    return [
        _build(
            payload.get("alert_id"),
            payload.get("service"),
            payload.get("alertname"),
            payload.get("severity"),
            payload.get("summary"),
            payload.get("labels"),
        )
    ]
