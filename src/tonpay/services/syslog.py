"""Mirrors WARNING+ log records (already redacted) into the system_events table for the admin panel."""
from __future__ import annotations

import asyncio
import logging

from ..security.redact import redact
from ..store.base import Store


class DbLogHandler(logging.Handler):
    def __init__(self, maxsize: int = 1000) -> None:
        super().__init__(level=logging.WARNING)
        self.queue: asyncio.Queue[tuple[str, str, str]] = asyncio.Queue(maxsize)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = redact(record.getMessage())[:1000]
            self.queue.put_nowait((record.levelname, record.name[:60], msg))
        except Exception:  # noqa: BLE001 - logging must never raise
            pass

    async def drain_forever(self, store: Store) -> None:
        while True:
            level, src, msg = await self.queue.get()
            try:
                await store.add_system_event(level, src, msg)
            except Exception:  # noqa: BLE001
                await asyncio.sleep(1)
