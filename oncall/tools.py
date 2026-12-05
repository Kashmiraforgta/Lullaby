"""Investigation tools the agent can call. Every tool returns a string and never raises."""
from __future__ import annotations

import json
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from oncall.config import Settings
from oncall.metrics import bucketed, read_log_entries
from oncall.redact import redact
from oncall.store import Store

MAX_TOOL_OUTPUT = 6000


@dataclass
class ToolContext:
    settings: Settings
    store: Store


def _int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    return max(lo, min(hi, n))


def search_logs(ctx: ToolContext, query: str = "", level: str | None = None,
                minutes: Any = 30, limit: Any = 20) -> str:
    minutes, limit = _int(minutes, 30, 1, 1440), _int(limit, 20, 1, 50)
    entries = read_log_entries(ctx.settings.log_file, since=time.time() - minutes * 60)
    counts = Counter(str(e.get("level", "")).upper() for e in entries)
    summary = ("Entries in this window by level (unfiltered): "
               + (", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "none"))
    q = (query or "").lower().strip()
    lvl = level.upper() if isinstance(level, str) and level else None
    groups: dict[tuple, dict] = {}
    for e in entries:
        if lvl and str(e.get("level", "")).upper() != lvl:
            continue
        haystack = " ".join(str(e.get(k, "")) for k in ("msg", "error", "traceback", "path")).lower()
        if q and q not in haystack:
            continue
        key = (e.get("level"), e.get("msg"), e.get("error"), e.get("status"))
        g = groups.get(key)
        if g is None:
            groups[key] = {"count": 1, "first": e["ts"], "last": e["ts"], "entry": e}
        else:
            g.update(count=g["count"] + 1, last=e["ts"], entry=e)
    if not groups:
        return f"No matching log entries in the last {minutes} minutes.\n{summary}"
    lines = []
    for g in sorted(groups.values(), key=lambda g: g["entry"]["_epoch"], reverse=True)[:limit]:
        e = g["entry"]
        line = (f"[{e.get('level')}] x{g['count']} first={g['first']} last={g['last']} "
                f"status={e.get('status')} msg={e.get('msg')}")
        if e.get("error"):
            line += f" error={e['error']}"
        if e.get("duration_ms") is not None:
            line += f" duration_ms={e['duration_ms']}"
        if e.get("traceback"):
            line += "\n    traceback (tail): " + str(e["traceback"])[-500:].replace("\n", "\n    ")
        lines.append(line)
    if lvl or q:
        lines.append(summary)  # shows what the filter hid, so a WARNING cannot be missed by searching only ERROR
    return "\n".join(lines)


def query_metrics(ctx: ToolContext, minutes: Any = 15, bucket_minutes: Any = 5) -> str:
    minutes, bucket = _int(minutes, 15, 1, 1440), _int(bucket_minutes, 5, 1, 60)
    rows = bucketed(ctx.settings.log_file, time.time() - minutes * 60, bucket * 60)
    if not rows:
        return f"No request data in the last {minutes} minutes."
    head = f"request metrics, last {minutes}m, {bucket}m buckets (5xx counts as error)"
    return head + "\n" + "\n".join(
        f"{r['start']} requests={r['requests']} error_rate={r['error_rate']} p95_latency_ms={r['p95_latency_ms']}"
        for r in rows
    )


def get_recent_deploys(ctx: ToolContext, limit: Any = 5) -> str:
    limit = _int(limit, 5, 1, 20)
    try:
        deploys = json.loads(ctx.settings.deploys_file.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return "No deploy records found."
    now = time.time()
    lines = []
    for d in sorted(deploys, key=lambda d: d.get("time", ""), reverse=True)[:limit]:
        try:
            age = f"{int((now - datetime.fromisoformat(d['time']).timestamp()) / 60)}m ago"
        except (KeyError, ValueError):
            age = "unknown age"
        lines.append(f"{d.get('time')} ({age}) sha={d.get('sha')} author={d.get('author')} message={d.get('message')}")
    return "\n".join(lines) or "No deploy records found."


def read_file(ctx: ToolContext, path: str, start: Any = 1, end: Any = 120) -> str:
    target = (ctx.settings.root / str(path)).resolve()
    allowed = [d.resolve() for d in ctx.settings.code_dirs]
    if target.name.startswith(".env") or not any(target == d or d in target.parents for d in allowed):
        return f"ERROR: '{path}' is outside the readable code directories."
    if not target.is_file():
        return f"ERROR: file '{path}' not found."
    start = _int(start, 1, 1, 10**6)
    end = min(_int(end, 120, 1, 10**6), start + 199)
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    out = [f"{i:>4}: {lines[i - 1]}" for i in range(start, min(end, len(lines)) + 1)]
    return "\n".join(out) or f"(no lines in range {start}-{end}; file has {len(lines)} lines)"


def search_past_incidents(ctx: ToolContext, query: str, limit: Any = 3) -> str:
    hits = ctx.store.search_similar(str(query), _int(limit, 3, 1, 10))
    if not hits:
        return "No similar resolved incidents found."
    return "\n".join(
        f"incident #{h['incident_id']} alert={h['alertname']} root_cause={h['root_cause']} fix={h['action']}"
        for h in hits
    )


TOOLS = {
    "search_logs": search_logs,
    "query_metrics": query_metrics,
    "get_recent_deploys": get_recent_deploys,
    "read_file": read_file,
    "search_past_incidents": search_past_incidents,
}


def _spec(name: str, description: str, properties: dict, required: list[str] | None = None) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required or []},
        },
    }


TOOL_SPECS = [
    _spec(
        "search_logs",
        "Search recent service logs. Identical lines are grouped with a count. Use query for a substring "
        "(e.g. an error name). Omit level to search all levels at once; slow queries and other performance "
        "problems are logged at WARNING, not ERROR.",
        {
            "query": {"type": "string", "description": "case-insensitive substring to match"},
            "level": {"type": "string", "description": "ERROR, WARNING or INFO"},
            "minutes": {"type": "integer", "description": "look-back window, default 30"},
            "limit": {"type": "integer", "description": "max groups returned, default 20"},
        },
    ),
    _spec(
        "query_metrics",
        "Request count, error rate and p95 latency per time bucket. Use it to see when a problem started.",
        {
            "minutes": {"type": "integer", "description": "look-back window, default 15"},
            "bucket_minutes": {"type": "integer", "description": "bucket size, default 5"},
        },
    ),
    _spec("get_recent_deploys", "Recent deploys and config changes, newest first, with age.",
          {"limit": {"type": "integer", "description": "default 5"}}),
    _spec(
        "read_file",
        "Read a source file (numbered lines). Paths are relative to the project root, e.g. demo_app/service.py.",
        {
            "path": {"type": "string"},
            "start": {"type": "integer", "description": "first line, default 1"},
            "end": {"type": "integer", "description": "last line, default 120 (max 200 lines per call)"},
        },
        ["path"],
    ),
    _spec("search_past_incidents", "Find similar resolved incidents and what fixed them.",
          {"query": {"type": "string"}}, ["query"]),
]


def execute_tool(ctx: ToolContext, name: str, arguments: Any) -> str:
    fn = TOOLS.get(name)
    if fn is None:
        return f"ERROR: unknown tool '{name}'. Available: {', '.join(TOOLS)}"
    if not isinstance(arguments, dict):
        return "ERROR: tool arguments must be a JSON object"
    try:
        result = fn(ctx, **arguments)
    except TypeError as exc:
        result = f"ERROR: bad arguments for {name}: {exc}"
    except Exception as exc:  # noqa: BLE001 - a tool must never crash the agent loop
        result = f"ERROR: {name} failed: {type(exc).__name__}: {exc}"
    return redact(str(result))[:MAX_TOOL_OUTPUT]
