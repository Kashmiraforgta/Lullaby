"""Synthetic traffic.

  python -m demo_app.traffic --n 100 --rps 10 --url http://127.0.0.1:8001/checkout
"""
from __future__ import annotations

import argparse
import time
import urllib.error
import urllib.request

from demo_app.service import handle_checkout
from oncall.config import get_settings


def generate_direct(settings, n: int) -> int:
    """Call the service in-process (no HTTP). Returns the number of 5xx responses."""
    errors = 0
    for i in range(n):
        status, _ = handle_checkout(settings, {"order_id": i, "total": 49.99, "customer_id": f"c{i % 7}"})
        errors += status >= 500
    return errors


def generate_http(url: str, n: int, rps: float) -> int:
    errors = 0
    for _ in range(n):
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:
                status = resp.status
        except urllib.error.HTTPError as exc:
            status = exc.code
        except OSError:
            status = 599
        errors += status >= 500
        time.sleep(1.0 / rps)
    return errors


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8001/checkout")
    parser.add_argument("--n", type=int, default=100)
    parser.add_argument("--rps", type=float, default=10.0)
    args = parser.parse_args()
    errors = generate_http(args.url, args.n, args.rps)
    print(f"sent {args.n} requests, {errors} server errors")


if __name__ == "__main__":
    main()
