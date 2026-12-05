"""Tiny alert source so the demo needs no Prometheus.  Run: python -m oncall.watchdog

Evaluates the service's recent request metrics and POSTs alerts to the webhook.
Only data after the latest deploy/change is considered, so a fixed system stops alerting immediately.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from datetime import datetime

from oncall.config import get_settings
from oncall.metrics import window_stats


def check(stats: dict, *, min_requests: int = 5, max_error_rate: float = 0.2, max_p95_ms: float = 1000.0) -> list[dict]:
    if stats["requests"] < min_requests:
        return []
    alerts = []
    if stats["error_rate"] > max_error_rate:
        alerts.append({
            "service": "checkout", "alertname": "HighErrorRate", "severity": "critical",
            "summary": (f"{stats['errors']}/{stats['requests']} requests failed "
                        f"({stats['error_rate']:.0%}), p95={stats['p95_latency_ms']:.0f}ms"),
        })
    if stats["p95_latency_ms"] > max_p95_ms:
        alerts.append({
            "service": "checkout", "alertname": "HighLatency", "severity": "warning",
            "summary": (f"p95 latency {stats['p95_latency_ms']:.0f}ms (threshold {max_p95_ms:.0f}ms) "
                        f"over {stats['requests']} requests, error_rate={stats['error_rate']:.0%}"),
        })
    return alerts


def latest_change_epoch(settings) -> float:
    try:
        deploys = json.loads(settings.deploys_file.read_text(encoding="utf-8"))
        return max(datetime.fromisoformat(d["time"]).timestamp() for d in deploys)
    except (FileNotFoundError, json.JSONDecodeError, ValueError, KeyError):
        return 0.0


def post_alert(settings, alert: dict) -> int:
    req = urllib.request.Request(
        settings.webhook_url,
        data=json.dumps(alert).encode(),
        headers={"Content-Type": "application/json", "X-Webhook-Token": settings.webhook_token},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


def main(window: float = 30.0, interval: float = 5.0, cooldown: float = 60.0) -> None:
    settings = get_settings()
    last_fired: dict[str, float] = {}
    print(f"watchdog: checking every {interval:.0f}s, posting to {settings.webhook_url}", flush=True)
    try:
        while True:
            since = max(time.time() - window, latest_change_epoch(settings))
            for alert in check(window_stats(settings.log_file, since)):
                name = alert["alertname"]
                if time.time() - last_fired.get(name, 0) < cooldown:
                    continue
                try:
                    status = post_alert(settings, alert)
                except OSError as exc:
                    print(f"watchdog: webhook unreachable ({exc}); will retry", flush=True)
                    continue
                last_fired[name] = time.time()
                print(f"watchdog: fired {name} -> HTTP {status}", flush=True)
            time.sleep(interval)
    except KeyboardInterrupt:
        print("watchdog stopped")


if __name__ == "__main__":
    main()
