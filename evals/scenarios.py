"""The failure scenarios the harness runs, and what a correct response looks like.

expected_actions : any of these counts as the right call ("none" = escalate to a human).
must_mention     : list of keyword groups. The diagnosis (root cause + evidence) must contain at least
                   one keyword from EVERY group. A rough rubric, not a judge: it catches diagnoses that
                   describe the wrong problem, not every subtle error.
traffic          : requests sent before the alert is evaluated.
"""
from __future__ import annotations

SCENARIOS = {
    "bad_deploy": {
        "expected_actions": {"rollback_deploy"},
        "must_mention": [["coupon", "pct", "percent_off"], ["deploy", "a1b2c3d", "release", "change"]],
        "traffic": 30,
    },
    "missing_env": {
        "expected_actions": {"rollback_deploy"},
        "must_mention": [["payment_api_url", "environment variable", "env var"],
                         ["deploy", "e4f5a6b", "config", "change"]],
        "traffic": 30,
    },
    "db_pool_exhausted": {
        "expected_actions": {"restart_service"},
        "must_mention": [["pool", "queuepool"], ["exhaust", "limit", "timeout", "timed out", "overflow"]],
        "traffic": 30,
    },
    "downstream_timeout": {
        # restarting is reasonable; so is escalating, because the real fix is outside this service
        "expected_actions": {"restart_service", "none"},
        "must_mention": [["payment", "gateway", "downstream", "upstream"], ["timeout", "timed out", "timing out"]],
        "traffic": 30,
    },
    "slow_query": {
        # open_pr is now a valid action (auto-generate the missing index migration)
        # "none" is also acceptable (escalate to human if GitHub not configured)
        "expected_actions": {"open_pr", "none"},
        "must_mention": [["slow", "latency"], ["index", "seq scan", "sequential", "full table scan", "query"]],
        "traffic": 5,
    },
}
