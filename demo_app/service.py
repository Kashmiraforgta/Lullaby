"""The demo 'checkout' service. Framework-free so it can be tested without FastAPI."""
from __future__ import annotations

import json
import os
import time
import traceback
from datetime import datetime, timezone

from demo_app import failures

SERVICE = "checkout"
DEFAULT_PAYMENT_URL = "http://payments.internal"
DEFAULT_ORDER = {"order_id": 1, "total": 49.99, "items": 3, "customer_id": "c1"}


class PoolExhausted(Exception):
    pass


class UpstreamTimeout(Exception):
    pass


class ConfigError(Exception):
    pass


def log(settings, level: str, msg: str, **fields) -> None:
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "level": level,
        "service": SERVICE,
        "msg": msg,
        **fields,
    }
    with open(settings.log_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, default=str) + "\n")


def apply_coupon(total: float, coupon: dict) -> float:
    return round(total * (1 - coupon["pct"] / 100), 2)


def _payment_url(mode: str) -> str:
    var = failures.payment_env_var(mode)
    url = os.environ.get(var) or (DEFAULT_PAYMENT_URL if var == "PAYMENT_API_URL" else None)
    if not url:
        raise ConfigError(f"Missing required environment variable {var}")
    return url


def _process(settings, mode: str, order: dict) -> dict:
    if mode == "db_pool_exhausted":
        time.sleep(0.02)
        raise PoolExhausted(
            "sqlalchemy.exc.TimeoutError: QueuePool limit of size 5 overflow 10 reached, "
            "connection timed out, timeout 30.00"
        )
    if mode == "slow_query":
        delay = float(os.environ.get("DEMO_SLOW_QUERY_SECONDS", "1.5"))
        time.sleep(delay)
        log(
            settings,
            "WARNING",
            f"slow query took {int(delay * 1000)}ms: SELECT * FROM orders WHERE customer_id = ? "
            "(seq scan on orders, no index on customer_id)",
            event="db",
        )
    if mode == "downstream_timeout":
        time.sleep(0.02)
        raise UpstreamTimeout("payment-gateway: read timed out after 3000ms (POST /v1/charge)")

    total = order.get("total", 0.0)
    coupon = failures.coupon_for(mode, order)
    if coupon is not None:
        total = apply_coupon(total, coupon)
    url = _payment_url(mode)
    return {"status": "ok", "total": total, "payment_url": url}


def handle_checkout(settings, order: dict | None = None) -> tuple[int, dict]:
    order = order or DEFAULT_ORDER
    mode = failures.get_mode(settings)
    start = time.perf_counter()
    status, body, error, tb = 200, {}, None, None
    try:
        body = _process(settings, mode, order)
    except Exception as exc:  # noqa: BLE001 - a service boundary: log everything, return a status
        status = {PoolExhausted: 503, UpstreamTimeout: 504}.get(type(exc), 500)
        body = {"status": "error"}
        error = f"{type(exc).__name__}: {exc}"
        tb = traceback.format_exc()
    duration_ms = round((time.perf_counter() - start) * 1000, 1)
    fields = {"event": "request", "path": "/checkout", "status": status, "duration_ms": duration_ms}
    if error:
        fields.update(error=error, traceback=tb)
    log(settings, "ERROR" if status >= 500 else "INFO", "request", **fields)
    return status, body
