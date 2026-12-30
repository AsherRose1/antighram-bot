"""
agy_bot/webapp/ratelimit.py — Per-client-IP sliding-window rate limiter.

Trusts X-Forwarded-For strictly when the TCP peer IP matches trusted_proxy.
"""

from collections import deque
import ipaddress
import time
from typing import Deque, Dict, Optional, Tuple


DEFAULT_WINDOW_SECONDS = 60.0
DEFAULT_MAX_BUCKETS = 4096

DEFAULT_LIMITS: Dict[str, int] = {
    "auth_fail": 10,
    "read": 60,
    "mutation": 10,
}


def resolve_client_ip(
    peer_ip: Optional[str],
    x_forwarded_for: Optional[str],
    trusted_proxy: str = "",
) -> str:
    """Resolve client IP, trusting X-Forwarded-For only from trusted_proxy."""
    peer = (peer_ip or "unknown").strip() or "unknown"
    proxy = (trusted_proxy or "").strip()
    if not proxy or peer != proxy or not x_forwarded_for:
        return peer

    # Parse right-to-left to resist client-injected leading X-Forwarded-For entries.
    candidates = [part.strip() for part in x_forwarded_for.split(",") if part.strip()]
    valid_ips = []
    for raw in candidates:
        try:
            ipaddress.ip_address(raw)
            valid_ips.append(raw)
        except ValueError:
            continue

    if not valid_ips:
        return peer

    for ip in reversed(valid_ips):
        if ip != proxy:
            return ip
    return valid_ips[-1]


class RateLimiter:
    """Simple in-memory sliding-window rate limiter keyed by (bucket, ip)."""

    def __init__(
        self,
        limits: Optional[Dict[str, int]] = None,
        window_seconds: float = DEFAULT_WINDOW_SECONDS,
        max_buckets: int = DEFAULT_MAX_BUCKETS,
    ) -> None:
        self._limits = dict(DEFAULT_LIMITS if limits is None else limits)
        self._window = window_seconds
        self._max_buckets = max_buckets
        self._events: Dict[Tuple[str, str], Deque[float]] = {}

    def _prune_key(self, key: Tuple[str, str], cutoff: float) -> Optional[Deque[float]]:
        dq = self._events.get(key)
        if dq is None:
            return None
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if not dq:
            self._events.pop(key, None)
            return None
        return dq

    def _maybe_evict(self, cutoff: float) -> None:
        if len(self._events) < self._max_buckets:
            return
        empty_keys = []
        for k, dq in self._events.items():
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if not dq:
                empty_keys.append(k)
        for k in empty_keys:
            self._events.pop(k, None)
        while len(self._events) >= self._max_buckets:
            oldest_key = min(self._events, key=lambda k: self._events[k][-1])
            self._events.pop(oldest_key, None)

    def check(self, bucket: str, client_ip: str, now: Optional[float] = None) -> bool:
        """Check whether an action is allowed and record it if so."""
        limit = self._limits.get(bucket)
        if limit is None:
            return True
        ts_now = time.monotonic() if now is None else float(now)
        cutoff = ts_now - self._window
        key = (bucket, client_ip)
        dq = self._prune_key(key, cutoff)
        if dq is not None and len(dq) >= limit:
            return False
        self._maybe_evict(cutoff)
        if dq is None:
            dq = deque()
            self._events[key] = dq
        dq.append(ts_now)
        return True

    def is_limited(self, bucket: str, client_ip: str, now: Optional[float] = None) -> bool:
        """Check whether (bucket, client_ip) has already reached its limit without recording."""
        limit = self._limits.get(bucket)
        if limit is None:
            return False
        ts_now = time.monotonic() if now is None else float(now)
        cutoff = ts_now - self._window
        dq = self._prune_key((bucket, client_ip), cutoff)
        return dq is not None and len(dq) >= limit

    def record(self, bucket: str, client_ip: str, now: Optional[float] = None) -> bool:
        """Record an event (e.g. failed auth) and return True if still within limit."""
        return self.check(bucket, client_ip, now=now)
