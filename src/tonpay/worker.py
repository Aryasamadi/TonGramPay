"""Monitor worker: verification jobs, account scanning, expiry, notifications and heartbeat.

Everything is persisted in PostgreSQL (jobs with leases, cursors, notifications), so a restart or crash
never loses an event: leased jobs become claimable again after the lease expires.
"""
from __future__ import annotations

import asyncio
import logging
import os
import socket
import time

from .config import Settings
from .payments.engine import PaymentEngine
from .security.crypto import SecretBox
from .services.notifier import Notifier
from .store.base import Store
from .telegram.client import BotApi
from .ton.providers.base import ProviderPool
from .ton.providers.registry import bootstrap_from_env, build_pool

log = logging.getLogger(__name__)


class Worker:
    def __init__(self, store: Store, settings: Settings, api: BotApi, box: SecretBox) -> None:
        self.store = store
        self.s = settings
        self.api = api
        self.box = box
        self.pool: ProviderPool | None = None
        self.engine: PaymentEngine | None = None
        self.notifier = Notifier(api, store, settings)
        self.worker_id = f"{socket.gethostname()}:{os.getpid()}"
        self._providers_version: object = None
        self._stop = asyncio.Event()
        self._last_full_scan = 0.0

    async def reload_providers(self) -> None:
        version = await self.store.get_setting("providers_version")
        if self.pool is not None and version == self._providers_version:
            return
        old = self.pool
        self.pool = await build_pool(self.store, self.box)
        self.engine = PaymentEngine(self.store, self.pool, self.s)
        self._providers_version = version
        if old:
            await old.aclose()
        log.info("provider pool loaded: %s", [h.name for h in self.pool.handles])

    def _engine(self) -> PaymentEngine:
        if self.engine is None:  # explicit check instead of assert (python -O safe)
            raise RuntimeError("worker engine not initialised; providers not loaded")
        return self.engine

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        await bootstrap_from_env(self.store, self.box, self.s)
        await self.reload_providers()
        loops = [self._loop(self.jobs_once, self.s.worker_poll_seconds, "jobs"),
                 self._loop(self.scan_once, self.s.scan_interval_seconds, "scan"),
                 self._loop(self.sweep_once, 30, "expiry"),
                 self._loop(self.notifier.run_once, 2, "notify"),
                 self._loop(self.heartbeat, 15, "heartbeat"),
                 self._loop(self.reload_providers, 10, "providers")]
        tasks = [asyncio.create_task(x) for x in loops]
        await self._stop.wait()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.pool:
            await self.pool.aclose()

    async def _loop(self, fn, interval: float, name: str) -> None:  # type: ignore[no-untyped-def]
        while not self._stop.is_set():
            try:
                await fn()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("worker loop %s failed", name)
                await asyncio.sleep(min(30, interval * 3))
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    async def heartbeat(self) -> None:
        await self.store.set_setting("worker_heartbeat", time.time())

    async def jobs_once(self) -> None:
        engine = self._engine()
        now = time.time()
        for job in await self.store.claim_jobs(now, 20, lease=120):
            try:
                res = await engine.run_job(job)
            except Exception as exc:  # noqa: BLE001 - keep the job, retry later
                log.exception("job %s crashed", job.id)
                await self.store.finish_job(job.id, False, f"crash: {exc}"[:500], time.time() + 60)
                continue
            if res.done:
                await self.store.finish_job(job.id, True, res.note[:500] or None, None)
            else:
                # Jobs never die silently: after many attempts they keep retrying slowly and are shown in the panel.
                delay = res.retry_in or 30
                if job.attempts > 200:
                    delay = max(delay, 900)
                await self.store.finish_job(job.id, False, res.note[:500], time.time() + delay)

    async def scan_once(self) -> None:
        engine = self._engine()
        now = time.time()
        full = now - self._last_full_scan > self.s.scan_interval_seconds * 5
        for account, has_open in await self.store.list_scan_accounts():
            if has_open or full:
                await engine.scan_account(account)
        if full:
            self._last_full_scan = now

    async def sweep_once(self) -> None:
        engine = self._engine()
        await engine.sweep_expired()
