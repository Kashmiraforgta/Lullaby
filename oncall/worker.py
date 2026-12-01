"""Queue worker.  Run: python -m oncall.worker   (add --once to process a single incident and exit)"""
from __future__ import annotations

import argparse
import time

from oncall.agent import investigate
from oncall.config import Settings, get_settings
from oncall.notify import notify
from oncall.store import FAILED, Store
from oncall.tools import ToolContext


def run_once(store: Store, settings: Settings, llm) -> int | None:
    """Claim and investigate one incident. Returns its id, or None if the queue is empty."""
    store.requeue_stale(settings.stale_seconds, settings.max_attempts)
    incident = store.claim_next()
    if incident is None:
        return None
    iid = incident["id"]
    try:
        diag = investigate(incident, ToolContext(settings, store), llm)
    except Exception as exc:  # noqa: BLE001 - any failure is retried with backoff, then escalated
        outcome = store.record_failure(iid, f"{type(exc).__name__}: {exc}", settings.max_attempts)
        if outcome == FAILED:
            notify(settings, f"Incident #{iid} ({incident['alertname']}): investigation failed repeatedly. Needs a human.")
        return iid

    action = diag["recommended_action"]
    store.set_diagnosis(iid, diag, None if action["name"] == "none" else action)
    if action["name"] == "none":
        notify(settings, f"Incident #{iid} ({incident['alertname']}): {diag['summary'] or diag['root_cause']} "
                         f"No safe automatic action; a human should take over.")
    else:
        notify(settings, f"Incident #{iid} ({incident['alertname']}): {diag['summary'] or diag['root_cause']} "
                         f"Proposed: {action['name']} (confidence {diag['confidence']:.0%}). "
                         f"Approve: POST /incidents/{iid}/approve")
    return iid


def main() -> None:
    from oncall.llm import LLMClient

    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="process at most one incident, then exit")
    parser.add_argument("--interval", type=float, default=2.0, help="poll interval in seconds")
    args = parser.parse_args()

    settings = get_settings()
    store = Store(settings.db_path)
    llm = LLMClient(settings.llm_model, settings.llm_fallback_model)
    print(f"worker started: model={settings.llm_model} fallback={settings.llm_fallback_model or '-'}", flush=True)
    try:
        while True:
            handled = run_once(store, settings, llm)
            if args.once:
                break
            if handled is None:
                time.sleep(args.interval)
    except KeyboardInterrupt:
        print("worker stopped")


if __name__ == "__main__":
    main()
