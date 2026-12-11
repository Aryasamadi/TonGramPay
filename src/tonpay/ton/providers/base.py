"""Provider interface, errors, rate limiting and failover pool."""
from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Protocol

from ..models import AccountState, ChainTx

log = logging.getLogger(__name__)


class ProviderError(Exception):
    def __init__(self, message: str, *, retryable: bool = True, status: int | None = None,
                 rate_limited: bool = False, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status = status
        self.rate_limited = rate_limited
        self.retry_after = retry_after


class AllProvidersFailed(Exception):
    pass


class ChainProvider(Protocol):
    name: str
    kind: str
    reports_finality: bool

    async def transactions_by_message(self, msg_hash_hex: str, direction: str) -> list[ChainTx]: ...
    async def transaction_by_hash(self, tx_hash_hex: str) -> ChainTx | None: ...
    async def account_transactions(self, account_raw: str, after_lt: int, limit: int,
                                   start_utime: int | None = None) -> list[ChainTx]: ...
    async def account_state(self, account_raw: str) -> AccountState: ...
    async def get_public_key(self, account_raw: str) -> bytes: ...
    async def aclose(self) -> None: ...
    # Only finality-capable providers implement this: (seqno, gen_utime) of the indexer's last masterchain block.
    # async def masterchain_head(self) -> tuple[int, int]: ...


class AsyncTokenBucket:
    def __init__(self, rps: float) -> None:
        self.rps = max(0.1, rps)
        self.tokens = 1.0
        self.updated = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                self.tokens = min(max(1.0, self.rps), self.tokens + (now - self.updated) * self.rps)
                self.updated = now
                if self.tokens >= 1:
                    self.tokens -= 1
                    return
                await asyncio.sleep((1 - self.tokens) / self.rps)


@dataclass
class ProviderStats:
    requests: int = 0
    errors: int = 0
    rate_limited: int = 0
    consecutive_failures: int = 0
    last_success_at: float | None = None
    last_error_at: float | None = None
    last_error: str | None = None
    open_until: float = 0.0


@dataclass
class ProviderHandle:
    provider: ChainProvider
    db_id: int | None = None
    rps: float = 1.0
    role: str = "primary"
    priority: int = 100
    stats: ProviderStats = field(default_factory=ProviderStats)
    bucket: AsyncTokenBucket | None = None

    def __post_init__(self) -> None:
        if self.bucket is None:
            self.bucket = AsyncTokenBucket(self.rps)

    @property
    def name(self) -> str:
        return self.provider.name


HealthSink = Callable[[ProviderHandle, bool, str | None], Awaitable[None]]


class ProviderPool:
    """Ordered failover across providers with rate limiting, retries and a circuit breaker."""

    def __init__(self, handles: list[ProviderHandle], *, health_sink: HealthSink | None = None,
                 retries_per_provider: int = 2, base_backoff: float = 0.5, breaker_threshold: int = 5,
                 breaker_cooldown: float = 60.0, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self.handles = sorted(handles, key=lambda h: (0 if h.role == "primary" else 1, h.priority))
        self.health_sink = health_sink
        self.retries = retries_per_provider
        self.base_backoff = base_backoff
        self.breaker_threshold = breaker_threshold
        self.breaker_cooldown = breaker_cooldown
        self._sleep = sleep

    def available(self, *, finality_capable: bool = False) -> list[ProviderHandle]:
        now = time.monotonic()
        out = [h for h in self.handles if h.stats.open_until <= now]
        if finality_capable:
            out = [h for h in out if h.provider.reports_finality]
        return out

    async def call(self, op: str, *args: Any, finality_capable: bool = False,
                   exclude: set[str] | None = None) -> tuple[Any, str]:
        """Run ``op`` on the first healthy provider. Returns (result, provider_name)."""
        errors: list[str] = []
        candidates = [h for h in self.available(finality_capable=finality_capable)
                      if not exclude or h.name not in exclude]
        if not candidates:
            raise AllProvidersFailed("no provider available (all disabled, excluded or circuit open)")
        for h in candidates:
            for attempt in range(self.retries + 1):
                if h.bucket is None:  # set in __post_init__; never rely on assert (python -O)
                    h.bucket = AsyncTokenBucket(h.rps)
                await h.bucket.acquire()
                h.stats.requests += 1
                try:
                    result = await getattr(h.provider, op)(*args)
                except ProviderError as exc:
                    await self._record_failure(h, exc)
                    errors.append(f"{h.name}: {exc}")
                    if exc.rate_limited:
                        h.stats.rate_limited += 1
                    if not exc.retryable or attempt >= self.retries:
                        break
                    delay = exc.retry_after if exc.retry_after else self.base_backoff * (2 ** attempt)
                    await self._sleep(min(delay, 10.0) + random.uniform(0, 0.2))  # noqa: S311
                    continue
                except Exception as exc:  # noqa: BLE001 - parsing/network bugs must fail over
                    await self._record_failure(h, ProviderError(f"unexpected: {type(exc).__name__}: {exc}"))
                    errors.append(f"{h.name}: unexpected {type(exc).__name__}")
                    break
                await self._record_success(h)
                return result, h.name
        raise AllProvidersFailed("; ".join(errors)[:900])

    async def _record_success(self, h: ProviderHandle) -> None:
        h.stats.consecutive_failures = 0
        h.stats.last_success_at = time.time()
        if self.health_sink:
            await self.health_sink(h, True, None)

    async def _record_failure(self, h: ProviderHandle, exc: ProviderError) -> None:
        h.stats.errors += 1
        h.stats.consecutive_failures += 1
        h.stats.last_error_at = time.time()
        h.stats.last_error = str(exc)[:300]
        if h.stats.consecutive_failures >= self.breaker_threshold:
            h.stats.open_until = time.monotonic() + self.breaker_cooldown
            log.warning("provider circuit opened", extra={"ctx": {"provider": h.name}})
        if self.health_sink:
            await self.health_sink(h, False, str(exc)[:300])

    async def aclose(self) -> None:
        for h in self.handles:
            try:
                await h.provider.aclose()
            except Exception:  # noqa: BLE001
                pass
