"""Evaluation harness: inject each fault, let the agent handle it, score the result.

  python -m evals.run_eval --runs 2
  python -m evals.run_eval --runs 3 --scenarios bad_deploy,missing_env --model gemini/gemini-2.5-flash

Runs in-process against throwaway data directories, so no servers are needed: only the LLM.
Approval is automatic here (the harness plays the human clicking "approve").
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import statistics
import tempfile
import time
from datetime import datetime
from pathlib import Path

from demo_app import failures
from demo_app.traffic import generate_direct
from evals.scenarios import SCENARIOS
from oncall import actions, worker
from oncall.config import ROOT, get_settings
from oncall.llm import LLMClient
from oncall.metrics import window_stats
from oncall.store import RESOLVED, Store
from oncall.watchdog import check, latest_change_epoch


@contextlib.contextmanager
def _quiet():
    """Silence the [notify] output while scoring."""
    saved = (worker.notify, actions.notify)
    worker.notify = actions.notify = lambda *a, **k: None
    try:
        yield
    finally:
        worker.notify, actions.notify = saved


def default_llm(settings, scenario: str) -> LLMClient:
    return LLMClient(settings.llm_model, settings.llm_fallback_model)


def mentions_cause(diag: dict, groups: list) -> bool:
    text = (str(diag.get("root_cause", "")) + " " + " ".join(map(str, diag.get("evidence", [])))).lower()
    return all(any(k in text for k in group) for group in groups)


def _last_error(store: Store, iid: int) -> str:
    errors = []
    for e in store.events(iid):
        if e["kind"] == "investigation_failed":
            errors.append(e["data"].get("error"))
        elif e["kind"] == "escalated_to_human":
            errors.append(e["data"].get("reason"))
    return str(errors[-1]) if errors else "no diagnosis produced"


def run_scenario(name: str, llm_factory=default_llm) -> dict:
    spec = SCENARIOS[name]
    result = {"scenario": name, "error": None, "proposed_action": None, "action_ok": False, "cause_ok": False,
              "resolved": False, "success": False, "final_status": None, "confidence": None, "tool_calls": 0,
              "time_to_diagnosis_s": None, "remediation_s": None, "prompt_tokens": 0, "completion_tokens": 0,
              "fallback_used": False, "root_cause": None, "events": []}
    tmp = tempfile.mkdtemp(prefix="eval_")
    old_dir = os.environ.get("ONCALL_DATA_DIR")
    os.environ["ONCALL_DATA_DIR"] = tmp
    try:
        settings = get_settings()
        store = Store(settings.db_path)
        failures.inject(settings, name)
        generate_direct(settings, spec["traffic"])
        alerts = check(window_stats(settings.log_file, latest_change_epoch(settings)))
        if not alerts:
            result["error"] = "no alert would have fired for this fault"
            return result
        iid, _ = store.ingest_alert(alerts[0])

        llm = llm_factory(settings, name)
        started = time.time()
        with _quiet():
            worker.run_once(store, settings, llm)
        result["time_to_diagnosis_s"] = round(time.time() - started, 1)
        result.update(prompt_tokens=llm.prompt_tokens, completion_tokens=llm.completion_tokens,
                      fallback_used=llm.fallbacks_used > 0)

        incident = store.get_incident(iid)
        if not incident.get("diagnosis"):
            result["error"] = _last_error(store, iid)
            result["final_status"] = incident["status"]
            return result

        diag = incident["diagnosis"]
        action = diag["recommended_action"]["name"]
        result.update(proposed_action=action, confidence=diag["confidence"], tool_calls=diag.get("tool_calls", 0),
                      root_cause=diag["root_cause"], action_ok=action in spec["expected_actions"],
                      cause_ok=mentions_cause(diag, spec["must_mention"]))

        if action != "none":
            began = time.time()
            with _quiet():
                actions.approve(store, iid, "eval")
                actions.execute_and_verify(store, settings, iid, sleep=lambda s: generate_direct(settings, 10))
            result["remediation_s"] = round(time.time() - began, 1)

        incident = store.get_incident(iid)
        result["final_status"] = incident["status"]
        result["resolved"] = incident["status"] == RESOLVED
        result["success"] = result["action_ok"] and (action == "none" or result["resolved"])
        result["events"] = store.events(iid)
        return result
    except Exception as exc:  # noqa: BLE001 - one broken run must not abort the whole evaluation
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result
    finally:
        if old_dir is None:
            os.environ.pop("ONCALL_DATA_DIR", None)
        else:
            os.environ["ONCALL_DATA_DIR"] = old_dir
        shutil.rmtree(tmp, ignore_errors=True)


def _median(values: list):
    return round(statistics.median(values), 1) if values else None


def summarize(results: list) -> dict:
    n = len(results)
    diag_times = [r["time_to_diagnosis_s"] for r in results if r["proposed_action"] is not None]
    resolved_totals = [(r["time_to_diagnosis_s"] or 0) + (r["remediation_s"] or 0) for r in results if r["resolved"]]
    tokens = [r["prompt_tokens"] + r["completion_tokens"] for r in results]
    return {
        "runs": n,
        "success": sum(r["success"] for r in results),
        "action_ok": sum(r["action_ok"] for r in results),
        "cause_ok": sum(r["cause_ok"] for r in results),
        "resolved": sum(r["resolved"] for r in results),
        "escalated": sum(r["proposed_action"] == "none" for r in results),
        "errors": sum(bool(r["error"]) for r in results),
        "fallback_runs": sum(r["fallback_used"] for r in results),
        "median_diagnosis_s": _median(diag_times),
        "median_resolve_s": _median(resolved_totals),
        "avg_tokens": round(sum(tokens) / n) if n else 0,
    }


def render_markdown(results: list, model: str, baseline_minutes: float) -> str:
    rows = ["| Scenario | Runs | Correct action | Cause named | Auto-resolved | Median diagnosis (s) | Avg tokens |",
            "|---|---|---|---|---|---|---|"]
    for name in SCENARIOS:
        group = [r for r in results if r["scenario"] == name]
        if not group:
            continue
        s = summarize(group)
        diag = "-" if s["median_diagnosis_s"] is None else s["median_diagnosis_s"]
        rows.append(f"| {name} | {s['runs']} | {s['action_ok']}/{s['runs']} | {s['cause_ok']}/{s['runs']} | "
                    f"{s['resolved']}/{s['runs']} | {diag} | {s['avg_tokens']} |")
    total = summarize(results)
    lines = [f"# Eval results: {model}", "", f"Generated {datetime.now():%Y-%m-%d %H:%M}. "
             f"{total['runs']} runs across {len({r['scenario'] for r in results})} scenarios.", "", *rows, "",
             "## Overall", "",
             f"- End-to-end success (right call, and verified recovery when it acted): "
             f"**{total['success']}/{total['runs']}**",
             f"- Correct action chosen: {total['action_ok']}/{total['runs']}",
             f"- Root cause named correctly (keyword rubric): {total['cause_ok']}/{total['runs']}",
             f"- Auto-resolved with verified recovery: {total['resolved']}/{total['runs']}; "
             f"escalated to a human: {total['escalated']}",
             f"- Runs that errored before a diagnosis: {total['errors']}"]
    if total["fallback_runs"]:
        lines.append(f"- Runs that used the fallback model: {total['fallback_runs']}")
    if total["median_diagnosis_s"] is not None:
        lines.append(f"- Median time to diagnosis: {total['median_diagnosis_s']} s")
    if total["median_resolve_s"] is not None:
        saved = baseline_minutes - total["median_resolve_s"] / 60
        lines.append(f"- Median time from alert to verified recovery: {total['median_resolve_s']} s "
                     f"(about {saved:.0f} min faster than an assumed {baseline_minutes:.0f}-minute manual response)")
    lines += ["", "## Notes", "",
              "- The manual-response baseline is an assumption, not a measurement. State it when presenting.",
              "- Approval is automatic in this harness; in real use a human clicks once.",
              "- Cause correctness uses a keyword rubric per scenario (see `evals/scenarios.py`).",
              "- Fault traffic is synthetic and runs against a demo service, not production systems."]
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--runs", type=int, default=1, help="runs per scenario")
    parser.add_argument("--scenarios", default=",".join(SCENARIOS), help="comma-separated subset")
    parser.add_argument("--model", help="override LLM_MODEL, e.g. gemini/gemini-2.5-flash")
    parser.add_argument("--baseline-minutes", type=float, default=25.0, help="assumed manual response time")
    parser.add_argument("--out", default=str(ROOT / "evals" / "results"))
    args = parser.parse_args()

    names = [s.strip() for s in args.scenarios.split(",") if s.strip()]
    unknown = [s for s in names if s not in SCENARIOS]
    if unknown:
        parser.error(f"unknown scenario(s): {', '.join(unknown)}. Choose from: {', '.join(SCENARIOS)}")
    if args.model:
        os.environ["LLM_MODEL"] = args.model
    model = get_settings().llm_model

    results = []
    print(f"evaluating model={model}: {len(names)} scenarios x {args.runs} runs", flush=True)
    for name in names:
        for i in range(1, args.runs + 1):
            r = run_scenario(name)
            results.append(r)
            status = r["error"] or f"action={r['proposed_action']} resolved={r['resolved']}"
            print(f"[{name} {i}/{args.runs}] success={r['success']} {status} "
                  f"diag={r['time_to_diagnosis_s']}s", flush=True)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    stem = f"{datetime.now():%Y%m%d-%H%M%S}_{re.sub(r'[^A-Za-z0-9._-]', '_', model)}"
    (out / f"{stem}.json").write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    report = render_markdown(results, model, args.baseline_minutes)
    (out / f"{stem}.md").write_text(report, encoding="utf-8")
    print("\n" + report)
    print(f"saved: {out / (stem + '.md')}")


if __name__ == "__main__":
    main()
