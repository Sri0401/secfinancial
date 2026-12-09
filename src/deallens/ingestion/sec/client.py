"""HTTP client for SEC.gov that enforces the SEC's fair-access rules.

Rules (https://www.sec.gov/os/accessing-edgar-data, checked 2026-12-08):
- Declare a User-Agent with who you are and a contact email.
- Stay at or below 10 requests per second in total, across all machines.
- Download only what you need.

The client refuses to start without a valid User-Agent, refuses a rate above 10/s, spaces
requests evenly, and backs off when the SEC signals throttling.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import httpx

SEC_MAX_REQUESTS_PER_SECOND = 10.0
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
_RETRY_STATUSES = {429, 500, 502, 503, 504}


class SecPolicyError(ValueError):
    """Raised when a configuration would break the SEC's fair-access rules."""


def validate_user_agent(user_agent: str) -> str:
    ua = user_agent.strip()
    if not _EMAIL.search(ua) or len(ua.split()) < 2:
        raise SecPolicyError(
            "SEC_USER_AGENT must name you or your organisation and include a contact email, "
            "e.g. 'Jane Doe jane@example.com' (https://www.sec.gov/os/accessing-edgar-data)."
        )
    return ua


class RateLimiter:
    """Thread-safe limiter that spaces calls at least 1/rate seconds apart."""

    def __init__(
        self,
        rate_per_second: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if rate_per_second <= 0:
            raise ValueError("rate_per_second must be positive")
        self._interval = 1.0 / rate_per_second
        self._clock = clock
        self._sleep = sleep
        self._next_allowed = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            now = self._clock()
            if now < self._next_allowed:
                self._sleep(self._next_allowed - now)
                now = self._next_allowed
            self._next_allowed = now + self._interval


class SecClient:
    def __init__(
        self,
        user_agent: str,
        max_rps: float = 5.0,
        *,
        max_retries: int = 5,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if max_rps > SEC_MAX_REQUESTS_PER_SECOND:
            raise SecPolicyError(
                f"max_rps={max_rps} exceeds the SEC limit of {SEC_MAX_REQUESTS_PER_SECOND:g}/s."
            )
        self._limiter = RateLimiter(max_rps, sleep=sleep)
        self._sleep = sleep
        self._max_retries = max_retries
        self._http = httpx.Client(
            headers={
                "User-Agent": validate_user_agent(user_agent),
                "Accept-Encoding": "gzip, deflate",
            },
            timeout=httpx.Timeout(60.0, connect=15.0),
            follow_redirects=True,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> SecClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @contextmanager
    def stream(self, url: str) -> Iterator[httpx.Response]:
        """Stream a GET response, retrying throttling and server errors with backoff."""
        for attempt in range(self._max_retries + 1):
            self._limiter.wait()
            with self._http.stream("GET", url) as response:
                if response.status_code in _RETRY_STATUSES and attempt < self._max_retries:
                    self._sleep(_backoff_seconds(response, attempt))
                    continue
                response.raise_for_status()
                yield response
                return
        raise RuntimeError("unreachable")  # pragma: no cover

    def get_bytes(self, url: str) -> bytes:
        with self.stream(url) as response:
            return response.read()


def _backoff_seconds(response: httpx.Response, attempt: int) -> float:
    retry_after = response.headers.get("Retry-After", "")
    if retry_after.isdigit():
        return float(retry_after)
    # The SEC lifts a throttle once traffic has stayed under the limit for 10 minutes,
    # so back off generously: 2, 4, 8, ... seconds, capped at 10 minutes.
    return float(min(2 ** (attempt + 1), 600))
