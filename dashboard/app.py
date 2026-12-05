"""Streamlit dashboard — incident timeline and agent reasoning.

  streamlit run dashboard/app.py

Reads directly from the SQLite database; no server required.
"""
from __future__ import annotations

import sys
from pathlib import Path

# Allow running from project root without installing the package
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import json
import time
from datetime import datetime, timezone

import streamlit as st

from oncall.config import get_settings
from oncall.store import Store

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
st.set_page_config(
    page_title="On-call AI Engineer",
    page_icon=":rotating_light:",
    layout="wide",
    initial_sidebar_state="expanded",
)

settings = get_settings()
store = Store(settings.db_path)

AUTO_REFRESH = 5  # seconds

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

STATUS_ICON = {
    "open": "🟡",
    "investigating": "🔵",
    "diagnosed": "🟣",
    "awaiting_approval": "🟠",
    "remediating": "🔧",
    "resolved": "✅",
    "failed": "❌",
    "rejected": "🚫",
}

EVENT_ICON = {
    "alert_received": "🔔",
    "alert_deduped": "🔁",
    "investigation_started": "🔍",
    "tool_call": "🛠",
    "answer_rejected": "⚠️",
    "diagnosis": "🧠",
    "approved": "✅",
    "rejected": "🚫",
    "action_executed": "⚡",
    "verified": "✅",
    "verification_failed": "❌",
    "action_failed": "❌",
    "action_skipped": "⏭",
    "investigation_failed": "⚠️",
    "escalated_to_human": "🆘",
    "requeued_stale": "🔄",
}


def ts_to_str(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%H:%M:%S")


def age(epoch: float) -> str:
    secs = int(time.time() - epoch)
    if secs < 60:
        return f"{secs}s ago"
    if secs < 3600:
        return f"{secs // 60}m ago"
    return f"{secs // 3600}h ago"


# ---------------------------------------------------------------------------
# Sidebar: incident list
# ---------------------------------------------------------------------------
st.sidebar.title(":rotating_light: On-call AI")
st.sidebar.caption("Auto-refreshes every 5 seconds")

incidents = store.list_incidents(limit=100)

if not incidents:
    st.sidebar.info("No incidents yet. Inject a fault to start.")
    st.title("No incidents")
    st.stop()

# Build sidebar list
incident_labels = []
for inc in incidents:
    icon = STATUS_ICON.get(inc["status"], "⚪")
    incident_labels.append(f"{icon} #{inc['id']} {inc['alertname']} ({inc['status']})")

selected_idx = st.sidebar.radio(
    "Incidents (newest first)",
    range(len(incidents)),
    format_func=lambda i: incident_labels[i],
    index=0,
)
selected = incidents[selected_idx]
iid = selected["id"]

# ---------------------------------------------------------------------------
# Main: incident header
# ---------------------------------------------------------------------------
icon = STATUS_ICON.get(selected["status"], "⚪")
st.title(f"{icon} Incident #{iid} — {selected['alertname']}")

col1, col2, col3, col4 = st.columns(4)
col1.metric("Service", selected["service"])
col2.metric("Severity", selected["severity"].upper())
col3.metric("Status", selected["status"])
col4.metric("Created", age(selected["created_at"]))

st.caption(f"**Summary:** {selected.get('summary') or '—'}")

# ---------------------------------------------------------------------------
# Approve / Reject buttons (if awaiting)
# ---------------------------------------------------------------------------
if selected["status"] == "awaiting_approval":
    diag = selected.get("diagnosis") or {}
    action = (diag.get("recommended_action") or {})
    action_name = action.get("name", "?")
    conf = diag.get("confidence", 0)
    reason = action.get("reason", "")

    st.info(f"**Waiting for approval** — proposed action: `{action_name}` "
            f"(confidence {conf:.0%})\n\n{reason}")
    btn_col1, btn_col2, _ = st.columns([1, 1, 6])
    if btn_col1.button("✅ Approve", type="primary"):
        import urllib.request, urllib.error  # noqa: E401
        try:
            req = urllib.request.Request(
                f"http://localhost:8000/incidents/{iid}/approve",
                data=b"",
                method="POST",
            )
            urllib.request.urlopen(req, timeout=5)
            st.success("Approved. The fix is running.")
        except Exception as exc:
            st.error(f"Could not reach the server: {exc}\n\n"
                     f"Run manually: `curl -X POST localhost:8000/incidents/{iid}/approve`")
    if btn_col2.button("❌ Reject"):
        import urllib.request, urllib.error  # noqa: E401
        try:
            req = urllib.request.Request(
                f"http://localhost:8000/incidents/{iid}/reject",
                data=b"",
                method="POST",
            )
            urllib.request.urlopen(req, timeout=5)
            st.warning("Rejected.")
        except Exception as exc:
            st.error(f"Could not reach the server: {exc}\n\n"
                     f"Run manually: `curl -X POST localhost:8000/incidents/{iid}/reject`")

# ---------------------------------------------------------------------------
# Diagnosis card
# ---------------------------------------------------------------------------
diag = selected.get("diagnosis")
if diag:
    with st.expander("🧠 Diagnosis", expanded=True):
        d_col1, d_col2 = st.columns([3, 1])
        d_col1.markdown(f"**Root cause:** {diag.get('root_cause', '—')}")
        d_col2.metric("Confidence", f"{diag.get('confidence', 0):.0%}")

        evidence = diag.get("evidence") or []
        if evidence:
            st.markdown("**Evidence:**")
            for e in evidence:
                st.markdown(f"- {e}")

        action = diag.get("recommended_action") or {}
        if action.get("name") and action["name"] != "none":
            st.markdown(f"**Proposed action:** `{action['name']}` — {action.get('reason', '')}")
        else:
            st.markdown(f"**Escalated:** {action.get('reason', 'no safe automatic action')}")

        if diag.get("summary"):
            st.caption(diag["summary"])

# ---------------------------------------------------------------------------
# Timeline
# ---------------------------------------------------------------------------
st.subheader("📋 Event timeline")

events = store.events(iid)
for ev in events:
    icon = EVENT_ICON.get(ev["kind"], "•")
    ts_str = ts_to_str(ev["ts"])
    data = ev["data"]

    if ev["kind"] == "tool_call":
        name = data.get("name", "?")
        args = data.get("args") or {}
        preview = data.get("result_preview", "")
        with st.expander(f"{icon} `{ts_str}` **tool_call** — `{name}`", expanded=False):
            st.code(json.dumps(args, indent=2), language="json")
            st.caption("Result preview:")
            st.text(preview[:800] + ("…" if len(preview) > 800 else ""))

    elif ev["kind"] == "diagnosis":
        diag_data = data.get("diagnosis") or {}
        with st.expander(f"{icon} `{ts_str}` **diagnosis**", expanded=False):
            st.json(diag_data)

    elif ev["kind"] in ("verified", "verification_failed"):
        stats = data.get("stats") or {}
        label = "✅ Recovery verified" if ev["kind"] == "verified" else "❌ Verification failed"
        col_a, col_b, col_c = st.columns(3)
        col_a.metric("Requests (post-fix)", stats.get("requests", "—"))
        col_b.metric("Error rate", f"{stats.get('error_rate', 0):.1%}")
        col_c.metric("p95 latency ms", stats.get("p95_latency_ms", "—"))
        st.caption(f"{icon} `{ts_str}` {label}: {data.get('reason', '')}")

    elif ev["kind"] in ("investigation_failed", "escalated_to_human", "answer_rejected"):
        st.warning(f"{icon} `{ts_str}` **{ev['kind']}**: {data.get('error') or data.get('reason') or ''}")

    elif ev["kind"] == "action_executed":
        st.success(f"{icon} `{ts_str}` **action_executed** — `{data.get('action')}`: {data.get('outcome')}")

    else:
        # Generic row
        summary_text = json.dumps(data, default=str)
        if len(summary_text) > 120:
            summary_text = summary_text[:120] + "…"
        st.markdown(f"{icon} `{ts_str}` **{ev['kind']}** {summary_text}")

# ---------------------------------------------------------------------------
# Live metrics chart
# ---------------------------------------------------------------------------
from oncall.metrics import bucketed  # noqa: E402

rows = bucketed(settings.log_file, time.time() - 15 * 60, 60)
if rows:
    st.subheader("📈 Last 15 minutes (1-minute buckets)")
    import pandas as pd  # type: ignore[import]
    df = pd.DataFrame(rows)
    df["start"] = pd.to_datetime(df["start"])
    df = df.set_index("start")
    tab1, tab2 = st.tabs(["Error rate", "p95 latency ms"])
    tab1.line_chart(df["error_rate"])
    tab2.line_chart(df["p95_latency_ms"])

# ---------------------------------------------------------------------------
# Auto-refresh
# ---------------------------------------------------------------------------
st.caption(f"Auto-refreshes every {AUTO_REFRESH}s — last updated {datetime.now().strftime('%H:%M:%S')}")
time.sleep(AUTO_REFRESH)
st.rerun()
