"""Fault injection for the demo service.

The active failure mode lives in a small JSON file so the fault injector (a CLI),
the demo app and the remediation executors all see the same state.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

MODES = ("none", "bad_deploy", "missing_env", "db_pool_exhausted", "downstream_timeout", "slow_query")

# Modes that simulate a recent deploy/config change also leave a deploy record.
_DEPLOY_FOR_MODE = {
    "bad_deploy": ("a1b2c3d", "Add new coupon service integration to checkout", "dev-alice"),
    "missing_env": ("e4f5a6b", "Switch payment client to PAYMENT_API_URL_V2", "dev-bob"),
}


def get_mode(settings) -> str:
    try:
        mode = json.loads(settings.failure_state_file.read_text(encoding="utf-8")).get("mode", "none")
    except (FileNotFoundError, json.JSONDecodeError, AttributeError):
        return "none"
    return mode if mode in MODES else "none"


def set_mode(settings, mode: str) -> None:
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode!r}; choose from {', '.join(MODES)}")
    tmp = settings.failure_state_file.with_suffix(".tmp")
    tmp.write_text(json.dumps({"mode": mode}), encoding="utf-8")
    os.replace(tmp, settings.failure_state_file)


def _read_deploys(settings) -> list:
    try:
        return json.loads(settings.deploys_file.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def record_deploy(settings, sha: str, message: str, author: str) -> None:
    deploys = _read_deploys(settings)
    deploys.append(
        {"sha": sha, "message": message, "author": author, "time": datetime.now(timezone.utc).isoformat()}
    )
    settings.deploys_file.write_text(json.dumps(deploys, indent=2), encoding="utf-8")


def inject(settings, mode: str) -> None:
    set_mode(settings, mode)
    if mode in _DEPLOY_FOR_MODE:
        sha, message, author = _DEPLOY_FOR_MODE[mode]
        record_deploy(settings, sha, message, author)


# --- hooks the service calls; they model "what the new deploy changed" ---------------------------

def payment_env_var(mode: str) -> str:
    """Name of the env var the payment client reads. The bad config deploy renamed it."""
    return "PAYMENT_API_URL_V2" if mode == "missing_env" else "PAYMENT_API_URL"


def coupon_for(mode: str, order: dict) -> dict | None:
    """Coupon payload for an order. After the bad deploy the coupon service returns a new format."""
    if mode == "bad_deploy":
        return {"code": "SAVE10", "percent_off": 10}
    return None
