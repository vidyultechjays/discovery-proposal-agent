"""Retries with exponential backoff and jitter, for calls that can fail for a moment."""
from __future__ import annotations

import random
import time
from typing import Callable, TypeVar

T = TypeVar("T")


def with_retries(fn: Callable[[], T], *, attempts: int, base_delay: float,
                 retry_on: Callable[[Exception], bool],
                 on_retry: Callable[[int, Exception, float], None] | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> T:
    """Call fn; on an error retry_on accepts, wait base_delay * 2**(n-1) * jitter and try again.
    Errors retry_on rejects, and the last error, are raised as they are."""
    for n in range(1, attempts + 1):
        try:
            return fn()
        except Exception as e:
            if n == attempts or not retry_on(e):
                raise
            delay = base_delay * 2 ** (n - 1) * random.uniform(0.5, 1.5)
            if on_retry:
                on_retry(n, e, delay)
            sleep(delay)
    raise AssertionError("unreachable")


def is_transient_http(e: Exception) -> bool:
    """A failure worth retrying: a timeout, a dropped connection, a rate limit or a server error."""
    import httpx
    if isinstance(e, (httpx.TimeoutException, httpx.ConnectError)):
        return True
    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        return code == 429 or code >= 500
    name = type(e).__name__  # ddgs raises its own TimeoutException / RatelimitException
    return name in {"TimeoutException", "RatelimitException"}
