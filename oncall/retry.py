"""Exponential backoff with jitter."""
from __future__ import annotations

import functools
import random
import time
from typing import Any, Callable


def call_with_retry(
    fn: Callable[[], Any],
    *,
    attempts: int = 3,
    base_delay: float = 0.5,
    max_delay: float = 8.0,
    exceptions: tuple = (Exception,),
    sleep: Callable[[float], None] = time.sleep,
    on_retry: Callable[[int, BaseException, float], None] | None = None,
) -> Any:
    last: BaseException | None = None
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except exceptions as exc:
            last = exc
            if attempt == attempts:
                break
            delay = min(max_delay, base_delay * 2 ** (attempt - 1)) * random.uniform(0.5, 1.0)
            if on_retry:
                on_retry(attempt, exc, delay)
            sleep(delay)
    assert last is not None
    raise last


def retry(**kwargs: Any) -> Callable:
    def decorator(fn: Callable) -> Callable:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kw: Any) -> Any:
            return call_with_retry(lambda: fn(*args, **kw), **kwargs)

        return wrapper

    return decorator
