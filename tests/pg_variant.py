"""Runs the engine scenario classes against a real PostgreSQL (TEST_DATABASE_URL). Used in CI only."""
from __future__ import annotations

import os

TABLES = ["notifications", "jobs", "transactions", "sent_reports", "payment_events", "wallet_observations",
          "payment_intents", "payment_links", "sign_challenges", "wallets", "user_states", "account_cursors",
          "webhook_events", "system_settings", "system_events", "reconciliation_logs", "providers", "users"]

_migrated = False


async def fresh_pg_store():
    global _migrated
    from tonpay.db.migrate import migrate
    from tonpay.store.pg import PgStore

    dsn = os.environ["TEST_DATABASE_URL"]
    if not _migrated:
        await migrate(dsn)
        _migrated = True
    store = await PgStore.connect(dsn, min_size=1, max_size=5)
    await store.pool.execute("TRUNCATE " + ", ".join(TABLES) + " RESTART IDENTITY CASCADE")
    return store


class PgMixin:
    async def make_store(self, clock):
        store = await fresh_pg_store()
        self.addAsyncCleanup(store.close)
        return store

    async def all_intents(self):
        from tonpay.store.pg import _intent
        return [_intent(r) for r in await self.store.pool.fetch("SELECT * FROM payment_intents")]

    async def all_notifs(self):
        from tonpay.store.pg import _notif
        return [_notif(r) for r in await self.store.pool.fetch("SELECT * FROM notifications")]

    async def all_jobs(self):
        from tonpay.store.pg import _job
        return [_job(r) for r in await self.store.pool.fetch("SELECT * FROM jobs")]

    async def tx_count(self):
        return int(await self.store.pool.fetchval("SELECT count(*) FROM transactions"))


def make_pg_variants(classes):
    return [type(f"Pg{cls.__name__}", (PgMixin, cls), {}) for cls in classes]
