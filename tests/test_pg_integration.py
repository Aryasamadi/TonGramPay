"""PostgreSQL-only integration tests (skipped unless TEST_DATABASE_URL is set; run in GitHub Actions)."""
from __future__ import annotations

import asyncio
import os
import unittest
import uuid

PG = os.environ.get("TEST_DATABASE_URL")


@unittest.skipUnless(PG, "TEST_DATABASE_URL not set")
class PgConstraintTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from tests.pg_variant import fresh_pg_store
        self.store = await fresh_pg_store()
        self.addAsyncCleanup(self.store.close)
        await self.store.upsert_user(1, "a", "A", None)
        await self.store.upsert_user(2, "b", "B", None)

    async def _intent(self, status="created"):
        from tonpay.store.models import Intent
        code = "TP" + uuid.uuid4().hex[:10].upper()
        return await self.store.create_intent(Intent("", code, code, 2, "0:" + "1" * 64, 10 ** 9, status,
                                                     payer_user_id=1, expires_at=2e9), actor="test")

    async def test_confirmed_without_tx_violates_check(self):
        import asyncpg
        it = await self._intent()
        with self.assertRaises(asyncpg.CheckViolationError):
            await self.store.pool.execute("UPDATE payment_intents SET status='confirmed' WHERE id=$1", uuid.UUID(it.id))

    async def test_audit_log_is_append_only(self):
        import asyncpg
        await self.store.audit(1, "x", "t", None)
        with self.assertRaises(asyncpg.RaiseError):
            await self.store.pool.execute("DELETE FROM audit_logs")
        with self.assertRaises(asyncpg.RaiseError):
            await self.store.pool.execute("UPDATE audit_logs SET action='y'")

    async def test_msg_hash_unique_and_idempotent(self):
        it = await self._intent()
        r1, c1 = await self.store.record_sent_report(it.id, 1, "a" * 64, "0:" + "2" * 64, "q", 1.0)
        r2, c2 = await self.store.record_sent_report(it.id, 1, "a" * 64, "0:" + "2" * 64, "q", 2.0)
        self.assertTrue(c1)
        self.assertFalse(c2)
        self.assertEqual(r1.id, r2.id)

    async def test_concurrent_job_claims_are_exclusive(self):
        for i in range(40):
            await self.store.enqueue_job("verify_report", str(i), 0)
        claims = await asyncio.gather(*(self.store.claim_jobs(10.0, 10, 60) for _ in range(8)))
        ids = [j.id for batch in claims for j in batch]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), 40)

    async def test_enqueue_dedup(self):
        a = await self.store.enqueue_job("verify_report", "7", 100)
        b = await self.store.enqueue_job("verify_report", "7", 50)
        self.assertEqual(a.id, b.id)

    async def test_job_created_at_uses_caller_clock(self):
        j = await self.store.enqueue_job("verify_report", "clock-1", 100, created_at=1_800_000_000.0)
        self.assertEqual(j.created_at, 1_800_000_000.0)

    async def test_one_open_intent_per_link_under_race(self):
        from tonpay.store.models import Intent, PaymentLink
        w = await self.store.add_wallet(2, "0:" + "3" * 64, "x", label=None, status="unverified", method="manual")
        link = await self.store.create_link(PaymentLink(0, "PAY_" + uuid.uuid4().hex[:16].upper(), 2, w.id, w.address_raw))

        async def mk():
            code = "TP" + uuid.uuid4().hex[:10].upper()
            return await self.store.create_intent(Intent("", code, code, 2, w.address_raw, 10 ** 9, "created",
                                                         link_id=link.id, payer_user_id=1, expires_at=2e9), "t")
        res = await asyncio.wait_for(asyncio.gather(*(mk() for _ in range(10))), timeout=30)
        self.assertEqual(len({r.id for r in res}), 1)

    async def test_micropay_challenge_one_open_per_address_and_verify(self):
        from tonpay.store.models import Challenge
        addr = "0:" + "4" * 64
        now = 1_800_000_000.0
        mk = lambda cid, uid: Challenge(cid, uid, "micro_payment", "p", "-239", now, now + 1800,  # noqa: E731
                                        address_raw=addr, amount_nano=10_004_000)
        ch, st = await self.store.create_micropay_challenge(mk("A" * 16, 1), now)
        self.assertEqual(st, "created")
        again, st2 = await self.store.create_micropay_challenge(mk("B" * 16, 1), now)
        self.assertEqual((again.id, st2), (ch.id, "existing"))
        self.assertEqual(again.amount_nano, 10_004_000)
        _, st3 = await self.store.create_micropay_challenge(mk("C" * 16, 2), now)
        self.assertEqual(st3, "busy")
        w = await self.store.consume_challenge_verify_wallet(ch.id, 1, now + 10, addr, "UQx", None,
                                                             method="micro_payment")
        self.assertEqual((w.status, w.method), ("verified", "micro_payment"))
        self.assertIsNone(await self.store.consume_challenge_verify_wallet(ch.id, 1, now + 11, addr, "UQx", None,
                                                                           method="micro_payment"))

    async def test_migrations_idempotent(self):
        from tonpay.db.migrate import migrate
        self.assertEqual(await migrate(PG), [])
        self.assertEqual(await migrate(PG, check_only=True), [])
