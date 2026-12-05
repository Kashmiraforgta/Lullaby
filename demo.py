"""Live demo script — runs the full incident flow in one terminal.

Usage:
  python demo.py bad_deploy       # inject and diagnose in one shot
  python demo.py --list           # show available fault modes
  python demo.py --no-approve     # stop after diagnosis (you approve manually)

The script drives the demo app and agent in-process (no servers needed).
It prints a running commentary so the audience can follow along.

For the full multi-terminal demo with the dashboard and Slack, see README.md.
"""
from __future__ import annotations

import argparse
import json
import sys
import time

from demo_app import failures, traffic
from demo_app.traffic import generate_direct
from evals.scenarios import SCENARIOS
from oncall import actions, worker
from oncall.config import get_settings
from oncall.llm import LLMClient
from oncall.metrics import window_stats
from oncall.store import AWAITING, RESOLVED, Store
from oncall.watchdog import check, latest_change_epoch


def _hr(title: str = "") -> None:
    line = "-" * 60
    print(f"\n{line}  {title}\n" if title else f"\n{line}\n")


def _wait(msg: str, seconds: float = 1.0) -> None:
    print(f"  [WAIT] {msg}", flush=True)
    time.sleep(seconds)


def run_demo(mode: str, auto_approve: bool = True) -> None:
    settings = get_settings()
    store = Store(settings.db_path)

    _hr(f"DEMO - fault: {mode}")
    print(f"  Service log : {settings.log_file}")
    print(f"  LLM model   : {settings.llm_model}")

    # -- step 1: inject fault -----------------------------------------------
    _hr("STEP 1 - Inject fault")
    failures.inject(settings, mode)
    print(f"  [OK] fault mode is now: {mode}")

    # -- step 2: generate failing traffic -----------------------------------
    _hr("STEP 2 - Send traffic (30 requests)")
    errors = generate_direct(settings, 30)
    print(f"  [OK] {errors}/30 requests failed")

    # -- step 3: check if an alert would fire -------------------------------
    _hr("STEP 3 - Watchdog evaluates metrics")
    since = max(0.0, latest_change_epoch(settings))
    stats = window_stats(settings.log_file, since)
    print(f"  requests={stats['requests']} error_rate={stats['error_rate']:.0%} "
          f"p95={stats['p95_latency_ms']:.0f}ms")
    alerts = check(stats)
    if not alerts:
        # slow_query produces latency not errors — check the whole log window
        stats2 = window_stats(settings.log_file, 0)
        alerts = check(stats2)
    if not alerts:
        print("  [WARN] No alert would fire for this fault with current traffic. "
              "Send more traffic:  python -m demo_app.traffic --n 50 --rps 20")
        return
    alert = alerts[0]
    print(f"  [OK] alert fired: {alert['alertname']} - {alert['summary']}")

    # -- step 4: ingest alert -----------------------------------------------
    _hr("STEP 4 - Alert ingested into incident queue")
    iid, created = store.ingest_alert(alert)
    print(f"  {'[OK] new' if created else '[->] deduped into'} incident #{iid}")

    # -- step 5: run investigation agent ------------------------------------
    _hr("STEP 5 - Agent investigates")
    # Suppress LiteLLM's noisy info banners
    import logging
    logging.getLogger("LiteLLM").setLevel(logging.ERROR)
    logging.getLogger("litellm").setLevel(logging.ERROR)

    llm = LLMClient(settings.llm_model, settings.llm_fallback_model)
    start = time.time()
    worker.run_once(store, settings, llm)
    elapsed = round(time.time() - start, 1)

    inc = store.get_incident(iid)
    diag = inc.get("diagnosis") or {}

    # If the worker caught an exception, the incident stays 'open' — show the error
    if inc["status"] == "open" and not diag:
        events = store.events(iid)
        for ev in reversed(events):
            if ev["kind"] == "investigation_failed":
                print(f"  [ERROR] Agent crashed: {ev['data'].get('error', '?')}")
                print(f"  Check that Ollama is running:  ollama serve")
                return
        print("  [ERROR] No diagnosis produced. Check that Ollama is running: ollama serve")
        return
    print(f"  [OK] diagnosis in {elapsed}s")
    print(f"  Root cause  : {diag.get('root_cause', '(no diagnosis)')}")
    print(f"  Confidence  : {diag.get('confidence', 0):.0%}")
    print(f"  Action      : {(diag.get('recommended_action') or {}).get('name', 'none')}")
    if diag.get("evidence"):
        print("  Evidence:")
        for e in diag["evidence"][:3]:
            print(f"    - {e}")

    if inc["status"] != AWAITING:
        print(f"\n  Incident status is '{inc['status']}' (escalated or already resolved). Demo done.")
        return

    if not auto_approve:
        action_name = (diag.get("recommended_action") or {}).get("name")
        print(f"\n  Approve manually:  curl -X POST localhost:8000/incidents/{iid}/approve")
        print(f"  Reject:            curl -X POST localhost:8000/incidents/{iid}/reject")
        return

    # -- step 6: approve + execute + verify ---------------------------------
    _hr("STEP 6 - Approve -> execute -> verify recovery")
    actions.approve(store, iid)
    print("  [OK] approved")

    # Send traffic during verification so the verifier has requests to judge
    def sleep_with_traffic(secs: float) -> None:
        n = max(1, int(secs * 5))  # ~5 req/s
        generate_direct(settings, n)
        time.sleep(min(secs, 0.1))

    ok = actions.execute_and_verify(store, settings, iid, sleep=sleep_with_traffic)

    inc = store.get_incident(iid)
    after = window_stats(settings.log_file, start)
    _hr("RESULT")
    if ok:
        print(f"  [RESOLVED] incident #{iid}")
        print(f"  Post-fix: {after['requests']} requests, "
              f"error rate {after['error_rate']:.0%}, "
              f"p95 {after['p95_latency_ms']:.0f}ms")
        saved = 25 * 60 - elapsed
        print(f"  Time from alert to verified recovery: {elapsed}s  "
              f"(~{saved / 60:.0f} min faster than a human)")
    else:
        print(f"  [FAILED] Fix did not resolve the incident (status: {inc['status']})")
        print(f"     Post-fix: {after['requests']} requests, "
              f"error rate {after['error_rate']:.0%}")

    # Print full timeline
    _hr("FULL TIMELINE")
    for ev in store.events(iid):
        ts = time.strftime("%H:%M:%S", time.localtime(ev["ts"]))
        data_str = json.dumps(ev["data"], default=str)
        if len(data_str) > 100:
            data_str = data_str[:100] + "..."
        print(f"  {ts} {ev['kind']:30s} {data_str}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", nargs="?", default="bad_deploy",
                        help=f"fault mode (default: bad_deploy). Choices: {', '.join(failures.MODES)}")
    parser.add_argument("--list", action="store_true", help="list fault modes and exit")
    parser.add_argument("--no-approve", action="store_true",
                        help="stop after diagnosis; approve / reject manually")
    args = parser.parse_args()

    if args.list:
        for m in failures.MODES:
            scenario = SCENARIOS.get(m)
            if scenario:
                expected = ", ".join(scenario["expected_actions"])
                print(f"  {m:25s} expected action: {expected}")
            else:
                print(f"  {m}")
        return

    if args.mode not in failures.MODES:
        print(f"Unknown mode '{args.mode}'. Run  python demo.py --list  to see options.")
        sys.exit(1)

    run_demo(args.mode, auto_approve=not args.no_approve)


if __name__ == "__main__":
    main()
