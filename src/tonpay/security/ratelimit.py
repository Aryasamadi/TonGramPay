"""In-process token-bucket rate limiter keyed by user id (protects bot handlers)."""
from __future__ import annotations

import time
from dataclasses import dataclass


@dataclass
class _Bucket:
    tokens: float
    updated: float


class RateLimiter:
    def __init__(self, capacity: int, refill_per_second: float, max_keys: int = 100_000) -> None:
        self.capacity = float(capacity)
        self.refill = refill_per_second
        self.max_keys = max_keys
        self._buckets: dict[object, _Bucket] = {}

    def allow(self, key: object, cost: float = 1.0, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else now
        b = self._buckets.get(key)
        if b is None:
            if len(self._buckets) >= self.max_keys:
                self._evict(t)
            b = _Bucket(self.capacity, t)
            self._buckets[key] = b
        b.tokens = min(self.capacity, b.tokens + (t - b.updated) * self.refill)
        b.updated = t
        if b.tokens >= cost:
            b.tokens -= cost
            return True
        return False

    def _evict(self, now: float) -> None:
        full_after = self.capacity / self.refill if self.refill > 0 else 3600
        stale = [k for k, b in self._buckets.items() if now - b.updated > full_after]
        for k in stale:
            del self._buckets[k]
        if len(self._buckets) >= self.max_keys:
            self._buckets.clear()
