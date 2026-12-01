"""Derive request metrics from the service's JSON logs.

Stand-in for Prometheus: same questions (error rate, latency), no extra infrastructure.
"""
from __future__ import annotations

import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path


def _epoch(ts: str) -> float | None:
    try:
        return datetime.fromisoformat(ts).timestamp()
    except (TypeError, ValueError):
        return None


def read_log_entries(path: Path, since: float | None = None, until: float | None = None) -> list[dict]:
    entries: list[dict] = []
    try:
        f = open(path, encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return entries
    with f:
        for line in f:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            epoch = _epoch(entry.get("ts"))
            if epoch is None:
                continue
            if since is not None and epoch < since:
                continue
            if until is not None and epoch > until:
                continue
            entry["_epoch"] = epoch
            entries.append(entry)
    return entries


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = max(0, math.ceil(p / 100 * len(ordered)) - 1)
    return ordered[k]


def _stats(entries: list[dict]) -> dict:
    requests = [e for e in entries if e.get("event") == "request"]
    errors = [e for e in requests if int(e.get("status", 0)) >= 500]
    durations = [float(e["duration_ms"]) for e in requests if e.get("duration_ms") is not None]
    return {
        "requests": len(requests),
        "errors": len(errors),
        "error_rate": round(len(errors) / len(requests), 4) if requests else 0.0,
        "p95_latency_ms": round(percentile(durations, 95), 1),
    }


def window_stats(path: Path, since: float, until: float | None = None) -> dict:
    return _stats(read_log_entries(path, since=since, until=until))


def bucketed(path: Path, since: float, bucket_seconds: int, until: float | None = None) -> list[dict]:
    until = until if until is not None else time.time()
    buckets: dict[int, list[dict]] = {}
    for e in read_log_entries(path, since=since, until=until):
        buckets.setdefault(int((e["_epoch"] - since) // bucket_seconds), []).append(e)
    out = []
    for idx in sorted(buckets):
        start = datetime.fromtimestamp(since + idx * bucket_seconds, tz=timezone.utc).isoformat(timespec="seconds")
        out.append({"start": start, **_stats(buckets[idx])})
    return out
