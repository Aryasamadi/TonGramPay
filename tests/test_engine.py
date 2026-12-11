"""Payment engine scenarios (simulated chain). Runs on MemoryStore; set TEST_DATABASE_URL to also run on PostgreSQL."""
from __future__ import annotations

import asyncio
import os
import unittest
from dataclasses import replace

from tonpay.payments.engine import PaymentEngine, PaymentError
from tonpay.payments.states import PaymentStatus as S
from tonpay.services.notifier import refund_hint
from tonpay.store.memory import MemoryStore
from tonpay.store.models import Cursor, PaymentLink
from tonpay.ton.providers.base import ProviderHandle, ProviderPool
from tests.fakes import Clock, FakeChain, h64, msg, rand_addr, settings, tx, widget_payment

TON = 10 ** 9


async def _noop_sleep(_: float) -> None:
    return None


class EngineBase(unittest.IsolatedAsyncioTestCase):
    store_factory = None

    async def make_store(self, clock: Clock):  # overridden by the PostgreSQL variant
        return MemoryStore(clock)

    async def asyncSetUp(self) -> None:
        self.clock = Clock()
        self.chain = FakeChain()
        self.pool = ProviderPool([ProviderHandle(self.chain, rps=1000)], sleep=_noop_sleep, retries_per_provider=0)
        self.s = settings()
        self.store = await self.make_store(self.clock)
        self.eng = PaymentEngine(self.store, self.pool, self.s, clock=self.clock)
        self.recipient_addr = rand_addr("recipient").raw
        self.payer_wallet = rand_addr("payer").raw
        await self.store.upsert_user(1, "payer", "Pay", None)
        await self.store.upsert_user(2, "recv", "Recv", None)
        await self.store.register_user(2, "Shop")
        w = await self.store.add_wallet(2, self.recipient_addr, "x", label=None, status="verified", method="sign_data",
                                        public_key_hex="00" * 32)
        self.link = await self.store.create_link(PaymentLink(0, "PAY_0123456789ABCDEF", 2, w.id, self.recipient_addr))
        await self.store.save_cursor(Cursor(self.recipient_addr, 0, None, min_utime=0))
        self.payer = await self.store.get_user(1)

    # Introspection helpers (overridden by the PostgreSQL variant)
    async def all_intents(self):
        return list(self.store.intents.values())

    async def all_notifs(self):
        return list(self.store.notifs.values())

    async def all_jobs(self):
        return list(self.store.jobs.values())

    async def tx_count(self):
        return len(self.store.txs)

    async def new_intent(self, amount: int = TON):
        it, created = await self.eng.create_intent(self.payer, self.link, amount)
        return it

    async def pay_widget(self, it, **kw):
        ans = await self.eng.prepare_widget_transaction(1, it.tracking_code)
        self.assertIn("transaction", ans, ans)
        mh, stx, rtx = widget_payment(self.chain, sender=self.payer_wallet, recipient=self.recipient_addr,
                                      value=kw.pop("value", it.amount_nano), comment=kw.pop("comment", it.comment),
                                      **kw)
        r = await self.eng.report_sent_transaction(1, it.tracking_code, mh, self.payer_wallet, "q1")
        self.assertEqual(r, "pending")
        return mh, stx, rtx

    async def run_jobs(self, rounds: int = 3):
        for _ in range(rounds):
            self.clock.advance(5)
            for j in await self.store.claim_jobs(self.clock(), 50, 60):
                res = await self.eng.run_job(j)
                await self.store.finish_job(j.id, res.done, None if res.done else res.note,
                                            None if res.done else self.clock() + (res.retry_in or 1))


class EngineScenarios(EngineBase):
    async def test_confirmed_widget_payment(self):
        it = await self.new_intent()
        _, _, rtx = await self.pay_widget(it)
        await self.run_jobs()
        it2 = await self.store.get_intent(it.id)
        self.assertEqual(it2.status, S.CONFIRMED.value)
        self.assertEqual(it2.payer_identity, "telegram_attested")
        self.assertEqual(it2.matched_tx_hash, rtx.hash_hex)
        self.assertEqual(it2.sender_address_raw, self.payer_wallet)
        kinds = sorted(n.kind for n in (await self.all_notifs()) if n.intent_id == it.id)
        self.assertIn("payer_receipt", kinds)
        self.assertIn("recipient_receipt", kinds)

    async def test_msg_hash_is_not_tx_hash(self):
        it = await self.new_intent()
        mh, stx, rtx = await self.pay_widget(it)
        await self.run_jobs()
        it2 = await self.store.get_intent(it.id)
        self.assertNotEqual(it2.matched_tx_hash, mh)
        self.assertNotEqual(it2.matched_tx_hash, stx.hash_hex)

    async def test_underpaid(self):
        it = await self.new_intent()
        await self.pay_widget(it, value=TON // 2)
        await self.run_jobs()
        self.assertEqual((await self.store.get_intent(it.id)).status, S.UNDERPAID.value)
        self.assertFalse(any(n.kind == "payer_receipt" for n in (await self.all_notifs())))

    async def test_overpaid(self):
        it = await self.new_intent()
        await self.pay_widget(it, value=TON * 2)
        await self.run_jobs()
        self.assertEqual((await self.store.get_intent(it.id)).status, S.OVERPAID.value)

    async def test_bounced(self):
        it = await self.new_intent()
        await self.pay_widget(it, bounce=True)
        await self.run_jobs()
        it2 = await self.store.get_intent(it.id)
        self.assertEqual(it2.status, S.BOUNCED.value)
        self.assertFalse(any(n.kind == "payer_receipt" for n in (await self.all_notifs())))

    async def test_failed_sender_tx(self):
        it = await self.new_intent()
        await self.pay_widget(it, sender_ok=False)
        await self.run_jobs()
        self.assertEqual((await self.store.get_intent(it.id)).status, S.FAILED.value)

    async def test_not_final_keeps_pending(self):
        it = await self.new_intent()
        await self.pay_widget(it, final=False)
        await self.run_jobs()
        st = (await self.store.get_intent(it.id)).status
        self.assertIn(st, (S.SUBMITTED.value, S.PENDING_VERIFICATION.value))

    async def test_redelivered_sent_transaction_is_idempotent(self):
        it = await self.new_intent()
        mh, _, _ = await self.pay_widget(it)
        for _ in range(3):
            self.assertEqual(await self.eng.report_sent_transaction(1, it.tracking_code, mh, self.payer_wallet, "q1"),
                             "pending")
        self.assertEqual(len(await self.store.list_sent_reports(it.id)), 1)
        await self.run_jobs()
        self.assertEqual((await self.store.get_intent(it.id)).status, S.CONFIRMED.value)
        self.assertEqual(sum(1 for n in (await self.all_notifs()) if n.kind == "payer_receipt"), 1)

    async def test_duplicate_second_payment_not_recredited(self):
        it = await self.new_intent()
        await self.pay_widget(it)
        await self.run_jobs()
        # Second transfer with the same tracking comment, reported via the widget again.
        mh2, _, rtx2 = widget_payment(self.chain, sender=self.payer_wallet, recipient=self.recipient_addr,
                                      value=it.amount_nano, comment=it.comment)
        await self.eng.report_sent_transaction(1, it.tracking_code, mh2, self.payer_wallet, "q2")
        await self.run_jobs()
        parent = await self.store.get_intent(it.id)
        self.assertEqual(parent.status, S.CONFIRMED.value)
        children = [x for x in (await self.all_intents()) if x.parent_id == it.id]
        self.assertEqual(len(children), 1)
        self.assertEqual(children[0].status, S.DUPLICATE.value)
        self.assertEqual(children[0].matched_tx_hash, rtx2.hash_hex)
        self.assertEqual(sum(1 for n in (await self.all_notifs()) if n.kind == "payer_receipt"), 1)

    async def test_wrong_destination_not_attributed(self):
        it = await self.new_intent()
        other = rand_addr("other").raw
        await self.pay_widget(it, to_other=other)
        await self.run_jobs()
        it2 = await self.store.get_intent(it.id)
        self.assertNotIn(it2.status, (S.CONFIRMED.value, S.OVERPAID.value))
        self.assertIsNone(it2.matched_tx_hash)

    async def test_provider_outage_then_recovery(self):
        it = await self.new_intent()
        await self.pay_widget(it)
        self.chain.down = True
        await self.run_jobs(2)
        self.assertNotEqual((await self.store.get_intent(it.id)).status, S.CONFIRMED.value)
        self.assertTrue(any(j.status == "queued" for j in (await self.all_jobs())), "job must not be lost")
        self.chain.down = False
        self.clock.advance(120)
        await self.run_jobs(3)
        self.assertEqual((await self.store.get_intent(it.id)).status, S.CONFIRMED.value)

    async def test_concurrent_payments_same_address(self):
        payers = []
        for i in range(30):
            uid = 100 + i
            await self.store.upsert_user(uid, f"u{i}", "U", None)
            payers.append(await self.store.get_user(uid))
        intents = await asyncio.gather(*(self.eng.create_intent(p, self.link, TON) for p in payers))
        wallets = {}
        for (it, _), p in zip(intents, payers):
            ans = await self.eng.prepare_widget_transaction(p.telegram_id, it.tracking_code)
            self.assertIn("transaction", ans)
            wallets[it.id] = rand_addr(f"w{p.telegram_id}").raw
        reports = []
        for (it, _), p in zip(intents, payers):
            mh, _, _ = widget_payment(self.chain, sender=wallets[it.id], recipient=self.recipient_addr,
                                      value=TON, comment=it.comment)
            reports.append(self.eng.report_sent_transaction(p.telegram_id, it.tracking_code, mh, wallets[it.id], None))
        await asyncio.gather(*reports)
        await self.run_jobs(3)
        hashes = set()
        for it, _ in intents:
            x = await self.store.get_intent(it.id)
            self.assertEqual(x.status, S.CONFIRMED.value)
            self.assertEqual(x.sender_address_raw, wallets[it.id])
            hashes.add(x.matched_tx_hash)
        self.assertEqual(len(hashes), 30)

    async def test_foreign_user_cannot_use_intent(self):
        it = await self.new_intent()
        self.assertEqual((await self.eng.prepare_widget_transaction(2, it.tracking_code))["error"], "not_found")
        self.assertEqual(await self.eng.report_sent_transaction(2, it.tracking_code, "a" * 64, self.payer_wallet, None),
                         "error:not_found")

    async def test_self_payment_rejected(self):
        owner = await self.store.get_user(2)
        with self.assertRaises(PaymentError):
            await self.eng.create_intent(owner, self.link, TON)

    async def test_open_intent_reused(self):
        a = await self.new_intent()
        b = await self.new_intent()
        self.assertEqual(a.id, b.id)


class ScannerScenarios(EngineBase):
    async def test_comment_only_goes_to_manual_review_by_default(self):
        it = await self.new_intent()
        self.chain.add(tx(account=self.recipient_addr,
                          in_msg=msg(src=rand_addr("tk").raw, dst=self.recipient_addr, value=TON, comment=it.comment)))
        await self.eng.scan_account(self.recipient_addr)
        x = await self.store.get_intent(it.id)
        self.assertEqual(x.status, S.MANUAL_REVIEW.value)
        self.assertEqual(x.payer_identity, "unproven")
        self.assertFalse(any(n.kind == "payer_receipt" for n in (await self.all_notifs())))

    async def test_comment_only_auto_confirm_when_enabled_is_unproven(self):
        self.eng.s = settings(allow_comment_only_confirmation=True)
        it = await self.new_intent()
        self.chain.add(tx(account=self.recipient_addr,
                          in_msg=msg(src=rand_addr("tk").raw, dst=self.recipient_addr, value=TON, comment=it.comment)))
        await self.eng.scan_account(self.recipient_addr)
        x = await self.store.get_intent(it.id)
        self.assertEqual(x.status, S.CONFIRMED.value)
        self.assertEqual(x.payer_identity, "unproven")

    async def test_payment_without_comment_is_anonymous(self):
        self.chain.add(tx(account=self.recipient_addr,
                          in_msg=msg(src=rand_addr("x").raw, dst=self.recipient_addr, value=TON, comment=None)))
        await self.eng.scan_account(self.recipient_addr)
        anon = [x for x in (await self.all_intents()) if x.status == S.ANONYMOUS.value]
        self.assertEqual(len(anon), 1)
        self.assertIsNone(anon[0].payer_user_id)

    async def test_same_amount_and_time_never_attributed(self):
        it = await self.new_intent()
        # Same amount, right time, but no/unknown comment: must NOT confirm the intent.
        self.chain.add(tx(account=self.recipient_addr,
                          in_msg=msg(src=rand_addr("y").raw, dst=self.recipient_addr, value=TON, comment="hello")))
        await self.eng.scan_account(self.recipient_addr)
        self.assertNotEqual((await self.store.get_intent(it.id)).status, S.CONFIRMED.value)

    async def test_tracking_code_paid_to_other_recipient_not_attributed(self):
        it = await self.new_intent()
        other = rand_addr("other-recipient").raw
        self.chain.add(tx(account=other, in_msg=msg(src=rand_addr("z").raw, dst=other, value=TON, comment=it.comment)))
        await self.store.save_cursor(Cursor(other, 0, None, min_utime=0))
        await self.eng.scan_account(other)
        self.assertEqual((await self.store.get_intent(it.id)).status, S.CREATED.value)

    async def test_scanner_then_widget_upgrades_identity(self):
        it = await self.new_intent()
        ans = await self.eng.prepare_widget_transaction(1, it.tracking_code)
        self.assertIn("transaction", ans)
        mh, _, rtx = widget_payment(self.chain, sender=self.payer_wallet, recipient=self.recipient_addr,
                                    value=TON, comment=it.comment)
        await self.eng.scan_account(self.recipient_addr)  # sees it before sent_transaction arrives
        self.assertEqual((await self.store.get_intent(it.id)).status, S.MANUAL_REVIEW.value)
        await self.eng.report_sent_transaction(1, it.tracking_code, mh, self.payer_wallet, "q")
        await self.run_jobs()
        x = await self.store.get_intent(it.id)
        self.assertEqual(x.status, S.CONFIRMED.value)
        self.assertEqual(x.payer_identity, "telegram_attested")

    async def test_scanner_rerun_no_double_record(self):
        it = await self.new_intent()
        self.chain.add(tx(account=self.recipient_addr,
                          in_msg=msg(src=rand_addr("tk").raw, dst=self.recipient_addr, value=TON, comment=it.comment)))
        await self.eng.scan_account(self.recipient_addr)
        await self.store.save_cursor(Cursor(self.recipient_addr, 0, None, min_utime=0))  # simulate cursor loss
        await self.eng.scan_account(self.recipient_addr)
        self.assertEqual(await self.tx_count(), 1)


class TimeoutScenarios(EngineBase):
    async def test_no_new_attempt_until_chain_checked(self):
        it = await self.new_intent()
        first = await self.eng.prepare_widget_transaction(1, it.tracking_code)
        self.assertIn("transaction", first)
        again = await self.eng.prepare_widget_transaction(1, it.tracking_code)
        self.assertEqual(again["transaction"]["valid_until"], first["transaction"]["valid_until"])
        self.clock.advance(self.s.tx_valid_seconds + 30)
        self.assertEqual((await self.eng.prepare_widget_transaction(1, it.tracking_code))["error"], "checking")
        self.clock.advance(self.s.expiry_grace_seconds + 30)
        await self.eng.scan_account(self.recipient_addr)
        nxt = await self.eng.prepare_widget_transaction(1, it.tracking_code)
        self.assertIn("transaction", nxt)
        self.assertGreater(nxt["transaction"]["valid_until"], first["transaction"]["valid_until"])

    async def test_expiry_requires_chain_check(self):
        it = await self.new_intent()
        await self.eng.prepare_widget_transaction(1, it.tracking_code)
        self.clock.advance(self.s.intent_ttl_seconds + 10)
        self.assertEqual(await self.eng.sweep_expired(), 0, "must not expire before scanning the chain")
        await self.eng.scan_account(self.recipient_addr)
        self.assertEqual(await self.eng.sweep_expired(), 1)
        self.assertEqual((await self.store.get_intent(it.id)).status, S.EXPIRED.value)

    async def test_late_payment_after_expiry_is_reviewed_not_lost(self):
        it = await self.new_intent()
        self.clock.advance(self.s.intent_ttl_seconds + 10)
        await self.eng.scan_account(self.recipient_addr)
        await self.eng.sweep_expired()
        self.chain.add(tx(account=self.recipient_addr, utime=int(self.clock()),
                          in_msg=msg(src=rand_addr("late").raw, dst=self.recipient_addr, value=TON, comment=it.comment)))
        await self.eng.scan_account(self.recipient_addr)
        x = await self.store.get_intent(it.id)
        self.assertEqual(x.status, S.MANUAL_REVIEW.value)
        self.assertIsNotNone(x.matched_tx_hash)

    async def test_pending_report_blocks_expiry(self):
        it = await self.new_intent()
        await self.pay_widget(it, final=False)
        self.clock.advance(self.s.intent_ttl_seconds + 1000)
        await self.eng.scan_account(self.recipient_addr)
        self.assertEqual(await self.eng.sweep_expired(), 0)


class DeferredMatchScenarios(EngineBase):
    """Regression tests for the v1.0.1 review findings. SIMULATED chain (fake provider), not a real network."""

    async def drive(self, seconds: float, step: float = 300) -> None:
        for _ in range(int(seconds // step)):
            self.clock.advance(step)
            await self.eng.scan_account(self.recipient_addr)
            await self.run_jobs(1)
            await self.eng.sweep_expired()

    def direct_tx(self, it, *, sender=None, value=None):
        return tx(account=self.recipient_addr, utime=int(self.clock()),
                  in_msg=msg(src=sender or self.payer_wallet, dst=self.recipient_addr,
                             value=value or it.amount_nano, comment=it.comment))

    async def kinds(self, intent_id=None):
        return [n.kind for n in await self.all_notifs() if intent_id is None or n.intent_id == intent_id]

    # Finding 1a: widget attempt never executes, the payer pays the same order through an external wallet link.
    async def test_external_payment_while_widget_report_pending_is_not_lost(self):
        it = await self.new_intent()
        await self.eng.prepare_widget_transaction(1, it.tracking_code)
        self.assertEqual(await self.eng.report_sent_transaction(1, it.tracking_code, h64("never-executed"),
                                                                self.payer_wallet, "q1"), "pending")
        t2 = self.direct_tx(it)
        self.chain.add(t2)
        await self.eng.scan_account(self.recipient_addr)
        await self.drive(3 * 3600)
        x = await self.store.get_intent(it.id)
        self.assertIsNotNone(await self.store.get_tx(t2.hash_hex), "the transfer must be recorded")
        self.assertNotEqual(x.status, S.EXPIRED.value, "a paid order must not be expired")
        self.assertEqual(x.status, S.MANUAL_REVIEW.value)  # matched by tracking code only: payer not attested
        self.assertEqual(x.matched_tx_hash, t2.hash_hex)
        self.assertNotIn("payer_receipt", await self.kinds())
        self.assertIn("admin_alert", await self.kinds(it.id))

    # Finding 1b: widget payment succeeds AND the payer also pays the same order externally.
    async def test_widget_and_external_payment_records_duplicate(self):
        it = await self.new_intent()
        _, _, rtx = await self.pay_widget(it)
        t2 = self.direct_tx(it)
        self.chain.add(t2)
        await self.eng.scan_account(self.recipient_addr)  # sees both while the widget report is pending
        await self.drive(1800)
        x = await self.store.get_intent(it.id)
        self.assertEqual(x.status, S.CONFIRMED.value)
        self.assertEqual(x.matched_tx_hash, rtx.hash_hex)
        self.assertEqual(x.payer_identity, "telegram_attested")
        self.assertIsNotNone(await self.store.get_tx(t2.hash_hex), "the second transfer must be recorded")
        dups = [i for i in await self.all_intents() if i.status == S.DUPLICATE.value and i.parent_id == it.id]
        self.assertEqual(len(dups), 1)
        self.assertEqual(dups[0].matched_tx_hash, t2.hash_hex)
        self.assertEqual((await self.kinds()).count("payer_receipt"), 1, "no second success receipt")

    # The fix must not degrade the normal path: scanner sees the widget tx first, still attested, no review.
    async def test_scanner_first_widget_payment_stays_attested(self):
        it = await self.new_intent()
        _, _, rtx = await self.pay_widget(it)
        await self.eng.scan_account(self.recipient_addr)
        await self.drive(900)
        x = await self.store.get_intent(it.id)
        self.assertEqual(x.status, S.CONFIRMED.value)
        self.assertEqual(x.payer_identity, "telegram_attested")
        self.assertEqual(x.matched_tx_hash, rtx.hash_hex)
        self.assertNotIn("admin_alert", await self.kinds())
        self.assertEqual(await self.tx_count(), 1)

    # Finding 2a: provider omits execution phases on first read; the transfer is re-read, not dropped.
    async def test_incomplete_provider_data_is_reread_not_dropped(self):
        it = await self.new_intent()
        good = self.direct_tx(it)
        self.chain.add(replace(good, aborted=None, compute_success=None, compute_skipped=None))
        await self.eng.scan_account(self.recipient_addr)
        self.assertIsNone(await self.store.get_tx(good.hash_hex), "incomplete data must not be settled")
        self.chain.txs = [good]  # the provider now returns the complete record
        await self.drive(900)
        self.assertIsNotNone(await self.store.get_tx(good.hash_hex))
        x = await self.store.get_intent(it.id)
        self.assertEqual(x.status, S.MANUAL_REVIEW.value)  # comment-only, payer not attested
        self.assertEqual(x.matched_tx_hash, good.hash_hex)

    # Finding 2b: data stays incomplete; evidence is recorded and an admin reviews it, nothing is credited.
    async def test_persistently_incomplete_data_goes_to_review_with_evidence(self):
        it = await self.new_intent()
        bad = replace(self.direct_tx(it), aborted=None, compute_success=None, compute_skipped=None)
        self.chain.add(bad)
        await self.eng.scan_account(self.recipient_addr)
        await self.drive(self.s.incomplete_data_review_seconds + 900)
        self.assertIsNotNone(await self.store.get_tx(bad.hash_hex), "evidence must be recorded")
        x = await self.store.get_intent(it.id)
        self.assertEqual(x.status, S.MANUAL_REVIEW.value)
        self.assertIsNone(x.matched_tx_hash, "incomplete evidence must never credit the order")
        self.assertNotIn("payer_receipt", await self.kinds())
        self.assertIn("admin_alert", await self.kinds(it.id))

    # Finding 3: a report that can never be resolved reaches an admin instead of retrying forever.
    async def test_stuck_widget_report_escalates_to_manual_review(self):
        it = await self.new_intent()
        await self.pay_widget(it, final=False)  # the indexer never shows the sender tx as final
        await self.drive(self.s.report_review_after_seconds + 900)
        x = await self.store.get_intent(it.id)
        self.assertEqual(x.status, S.MANUAL_REVIEW.value)
        self.assertIsNone(x.matched_tx_hash)
        self.assertIn("admin_alert", await self.kinds(it.id))
        self.assertNotIn("payer_receipt", await self.kinds())
        reports = await self.store.list_sent_reports(it.id)
        self.assertTrue(reports and all(r.status != "pending" for r in reports))

    async def test_provider_outage_escalates_but_never_credits(self):
        it = await self.new_intent()
        await self.pay_widget(it)
        self.chain.down = True
        await self.drive(self.s.report_review_after_seconds + 900)
        x = await self.store.get_intent(it.id)
        self.assertEqual(x.status, S.MANUAL_REVIEW.value)
        self.assertIsNone(x.matched_tx_hash)
        self.chain.down = False
        for h in self.pool.handles:  # the breaker cools down in real time (60 s); simulate that here
            h.stats.open_until = 0.0
        await self.eng.recheck_intent(it.id, 999)  # admin re-opens the report once providers are back
        await self.drive(900)
        x = await self.store.get_intent(it.id)
        self.assertEqual(x.status, S.CONFIRMED.value)
        self.assertEqual(x.payer_identity, "telegram_attested")


class IndexerLagAndFinalityScenarios(EngineBase):
    """v1.0.2 design-risk fixes. SIMULATED indexer (fake provider with a configurable head and lag)."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.chain.clock = self.clock

    async def test_lagging_indexer_blocks_new_attempt_and_expiry(self):
        it = await self.new_intent()
        first = await self.eng.prepare_widget_transaction(1, it.tracking_code)
        self.assertIn("transaction", first)
        self.chain.head_lag = 4000  # indexer is ~67 minutes behind the server clock
        self.clock.advance(self.s.tx_valid_seconds + self.s.expiry_grace_seconds + 60)
        await self.eng.scan_account(self.recipient_addr)
        self.assertEqual((await self.eng.prepare_widget_transaction(1, it.tracking_code))["error"], "checking",
                         "no new attempt while the indexer has not covered the previous attempt's validity")
        self.clock.advance(self.s.intent_ttl_seconds)
        await self.eng.scan_account(self.recipient_addr)
        self.assertEqual(await self.eng.sweep_expired(), 0, "must not expire on server time while the indexer lags")
        self.chain.head_lag = 0
        await self.eng.scan_account(self.recipient_addr)
        self.assertEqual(await self.eng.sweep_expired(), 1)
        self.assertEqual((await self.store.get_intent(it.id)).status, S.EXPIRED.value)

    async def test_unavailable_head_never_advances_coverage(self):
        it = await self.new_intent()
        self.chain.head_down = True
        self.clock.advance(self.s.intent_ttl_seconds + 600)
        await self.eng.scan_account(self.recipient_addr)
        self.assertEqual(await self.eng.sweep_expired(), 0)
        self.assertEqual((await self.store.get_intent(it.id)).status, S.CREATED.value)

    async def test_transaction_at_indexer_head_waits_for_next_block(self):
        it = await self.new_intent()
        self.chain.head_seqno = 123456  # same masterchain block as the transaction: not yet committed past it
        await self.pay_widget(it)
        await self.run_jobs()
        self.assertIn((await self.store.get_intent(it.id)).status,
                      (S.SUBMITTED.value, S.PENDING_VERIFICATION.value))
        self.assertNotIn("payer_receipt", [n.kind for n in await self.all_notifs()])
        self.chain.head_seqno = 123457
        await self.run_jobs()
        self.assertEqual((await self.store.get_intent(it.id)).status, S.CONFIRMED.value)

    async def test_overpaid_alerts_admin_with_excess(self):
        it = await self.new_intent()
        await self.pay_widget(it, value=TON * 2 + TON // 2)
        await self.run_jobs()
        x = await self.store.get_intent(it.id)
        self.assertEqual(x.status, S.OVERPAID.value)
        kinds = [(n.kind, n.user_id) for n in await self.all_notifs() if n.intent_id == it.id]
        self.assertIn(("admin_alert", 999), kinds)
        self.assertIn(("payer_receipt", 1), kinds)
        self.assertIn("1.5 TON", refund_hint(x))
        self.assertEqual(refund_hint(replace(x, status=S.CONFIRMED.value)), "")


def load_tests(loader, tests, pattern):  # noqa: D103 - include PostgreSQL variant when configured
    suite = unittest.TestSuite()
    for cls in (EngineScenarios, ScannerScenarios, TimeoutScenarios, DeferredMatchScenarios,
                IndexerLagAndFinalityScenarios):
        suite.addTests(loader.loadTestsFromTestCase(cls))
    if os.environ.get("TEST_DATABASE_URL"):
        from tests.pg_variant import make_pg_variants
        for cls in make_pg_variants((EngineScenarios, ScannerScenarios, TimeoutScenarios, DeferredMatchScenarios,
                IndexerLagAndFinalityScenarios)):
            suite.addTests(loader.loadTestsFromTestCase(cls))
    return suite
