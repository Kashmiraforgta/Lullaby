"""Remediation: allowlisted actions, human approval, execution and verification.

The EXECUTORS dict is the integration seam. The demo executors flip the fault-injection state;
for a real target replace them with `kubectl rollout undo`, `docker compose restart`, a GitHub revert PR, etc.
"""
from __future__ import annotations

import time
from typing import Callable

from demo_app import failures
from oncall.metrics import window_stats
from oncall.notify import notify
from oncall.store import AWAITING, FAILED, REJECTED, REMEDIATING, RESOLVED, Store

ALLOWED_ACTIONS = {
    "rollback_deploy": "Revert the most recent deploy or config change. Use when errors began right after a change.",
    "restart_service": "Restart the service. Use for leaked connections or stuck state when nothing changed recently.",
    "open_pr": ("Open a pull-request with an auto-generated code or database fix. "
                "Use ONLY for slow_query / missing index problems where no restart or rollback will help "
                "and the evidence clearly identifies the table and column."),
}


def _rollback(settings, params: dict) -> str:
    mode = failures.get_mode(settings)
    if mode in ("bad_deploy", "missing_env"):
        failures.set_mode(settings, "none")
        failures.record_deploy(settings, "rollback", f"Rollback of the change behind '{mode}'", "oncall-ai")
        return f"rolled back the recent change (fault '{mode}' cleared)"
    failures.record_deploy(settings, "rollback", "Rollback requested; no deploy-related fault found", "oncall-ai")
    return "rollback executed, but no deploy-related fault was found to revert"


def _restart(settings, params: dict) -> str:
    mode = failures.get_mode(settings)
    failures.record_deploy(settings, "restart", "Service restart by oncall-ai", "oncall-ai")
    if mode in ("db_pool_exhausted", "downstream_timeout"):
        failures.set_mode(settings, "none")
        return f"service restarted (transient fault '{mode}' cleared)"
    return "service restarted, but the fault persisted"


def _open_pr(settings, params: dict) -> str:
    # The incident_id and diagnosis come from the caller via params
    from oncall.github_pr import maybe_open_pr  # noqa: PLC0415
    incident_id = params.get("incident_id", 0)
    diagnosis = params.get("diagnosis", {})
    url = maybe_open_pr(settings, incident_id, diagnosis)
    if url:
        return f"PR opened: {url}"
    return ("PR not opened: GITHUB_TOKEN or GITHUB_REPO not configured. "
            "Set them in .env to enable auto-PRs.")


EXECUTORS: dict[str, Callable[[object, dict], str]] = {
    "rollback_deploy": _rollback,
    "restart_service": _restart,
    "open_pr": _open_pr,
}


def approve(store: Store, incident_id: int, who: str = "api") -> bool:
    """Atomic: a double-click or retry returns False the second time, so the action runs once."""
    return store.transition(incident_id, AWAITING, REMEDIATING, "approved", {"by": who})


def reject(store: Store, incident_id: int, who: str = "api") -> bool:
    return store.transition(incident_id, AWAITING, REJECTED, "rejected", {"by": who})


def verify_recovery(settings, since: float, *, sleep: Callable[[float], None] = time.sleep,
                    clock: Callable[[], float] = time.time, poll: float = 3.0) -> tuple[bool, dict, str]:
    """Judge recovery using ONLY requests made after the action. Decides as soon as there is enough traffic."""
    deadline = clock() + settings.verify_timeout
    while True:
        stats = window_stats(settings.log_file, since)
        if stats["requests"] >= settings.verify_min_requests:
            ok = (stats["error_rate"] <= settings.verify_max_error_rate
                  and stats["p95_latency_ms"] <= settings.verify_max_p95_ms)
            return ok, stats, "recovered" if ok else "errors or latency persist after the action"
        if clock() >= deadline:
            return False, stats, "not enough post-action traffic to verify recovery"
        sleep(poll)


def execute_and_verify(store: Store, settings, incident_id: int, *,
                       sleep: Callable[[float], None] = time.sleep,
                       clock: Callable[[], float] = time.time) -> bool:
    inc = store.get_incident(incident_id)
    action = (inc or {}).get("proposed_action") or {}
    executor = EXECUTORS.get(action.get("name"))
    if inc is None or inc["status"] != REMEDIATING or executor is None:
        store.add_event(incident_id, "action_skipped", {"status": (inc or {}).get("status"), "action": action})
        return False

    since = time.time()
    # For open_pr, inject incident context that the executor needs
    exec_params = dict(action.get("params") or {})
    if action.get("name") == "open_pr":
        exec_params.setdefault("incident_id", incident_id)
        exec_params.setdefault("diagnosis", inc.get("diagnosis") or {})
    try:
        outcome = executor(settings, exec_params)
    except Exception as exc:  # noqa: BLE001
        store.transition(incident_id, REMEDIATING, FAILED, "action_failed", {"error": repr(exc)})
        notify(settings, f"Incident #{incident_id}: action '{action['name']}' crashed ({exc!r}). Needs a human.")
        return False
    store.add_event(incident_id, "action_executed", {"action": action["name"], "outcome": outcome})

    ok, stats, reason = verify_recovery(settings, since, sleep=sleep, clock=clock)
    if ok:
        store.transition(incident_id, REMEDIATING, RESOLVED, "verified", {"stats": stats, "reason": reason})
        notify(settings, f"Incident #{incident_id} RESOLVED: '{action['name']}' worked. "
                         f"After the fix: {stats['requests']} requests, error rate {stats['error_rate']:.1%}.")
    else:
        store.transition(incident_id, REMEDIATING, FAILED, "verification_failed", {"stats": stats, "reason": reason})
        notify(settings, f"Incident #{incident_id}: '{action['name']}' did NOT fix it ({reason}). Needs a human.")
    return ok
