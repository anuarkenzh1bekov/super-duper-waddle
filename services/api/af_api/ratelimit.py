"""Small in-memory sliding-window rate limiter.

State is per process, which is enough for the single api instance of the MVP. With several
instances the limits would be per instance; move the counters to Redis at that point.
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable

from fastapi import Depends, Request

from af_api.errors import ApiError
from af_api.security import Principal, current_principal
from af_contracts import ErrorCode


class RateLimiter:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()
        self._clock = clock

    def _prune(self, key: str, window: float, now: float) -> deque[float]:
        q = self._hits[key]
        while q and now - q[0] >= window:
            q.popleft()
        return q

    def check(self, key: str, limit: int, window_s: float) -> float:
        """Record a hit. Returns 0 if allowed, else the seconds until the oldest hit expires."""
        with self._lock:
            now = self._clock()
            q = self._prune(key, window_s, now)
            if len(q) >= limit:
                return max(1.0, window_s - (now - q[0]))
            q.append(now)
            return 0.0

    def peek(self, key: str, limit: int, window_s: float) -> float:
        """Like check, but does not record a hit."""
        with self._lock:
            now = self._clock()
            q = self._prune(key, window_s, now)
            return max(1.0, window_s - (now - q[0])) if len(q) >= limit else 0.0

    def record(self, key: str, window_s: float) -> None:
        with self._lock:
            now = self._clock()
            self._prune(key, window_s, now).append(now)

    def sweep(self, max_age_s: float = 86400.0) -> None:
        """Drop idle keys so the table cannot grow without bound."""
        with self._lock:
            now = self._clock()
            for k in [k for k, q in self._hits.items() if not q or now - q[-1] > max_age_s]:
                del self._hits[k]


def client_ip(request: Request) -> str:
    """Address of the visitor. Behind the proxy it is the LAST entry of X-Forwarded-For: the proxy adds that one
    itself, while everything before it may be invented by the client to get around the limits."""
    if request.app.state.settings.trust_forwarded_for:
        fwd = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()
        if fwd:
            return fwd
    return request.client.host if request.client else "unknown"


def limited(retry_after: float) -> ApiError:
    return ApiError(ErrorCode.RATE_LIMITED, {"retry_after_seconds": int(retry_after)})


def enforce(request: Request, key: str, limit: int, window_s: float) -> None:
    s = request.app.state.settings
    if not s.rate_limit_enabled:
        return
    wait = request.app.state.limiter.check(key, limit, window_s)
    if wait:
        raise limited(wait)


def question_limit(request: Request, p: Principal = Depends(current_principal)) -> None:
    s = request.app.state.settings
    enforce(request, f"q:min:{p.subject}", s.rate_limit_questions_per_minute, 60)
    enforce(request, f"q:day:{p.subject}", s.rate_limit_questions_per_day, 86400)


def upload_limit(request: Request, p: Principal = Depends(current_principal)) -> None:
    enforce(request, f"up:{p.subject}", request.app.state.settings.rate_limit_uploads_per_hour, 3600)
