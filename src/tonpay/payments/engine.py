"""Payment orchestration: intents, widget queries, on-chain verification, scanning and expiry.

Golden rules implemented here:
* A payment is credited only from a final recipient-side transaction (never from a wallet reply).
* ``msg_hash`` (external message) and ``tx_hash`` (recipient transaction) are different things.
* Every Telegram-reported submission is persisted before anything else, then verified by a durable job.
* Nothing is marked expired/failed on a timeout without first checking the chain.
"""
from __future__ import annotations

import json
import logging
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from ..config import Settings
from ..store.base import DuplicateError, Store
from ..store.models import Cursor, Intent, Job, PaymentLink, User
from ..ton.address import AddressError, parse_address, same_address
from ..ton.comment import build_comment_payload, normalize_comment
from ..ton.models import ChainTx, configure_finality
from ..ton.providers.base import AllProvidersFailed, ProviderPool
from .codes import TRACKING_RE, new_tracking_code
from .states import OPEN, PaymentStatus as S
from .verifier import Expected, Outcome, Verdict, consistent, evaluate_incoming, evaluate_sender

log = logging.getLogger(__name__)
MSG_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
# Durable job that re-reads one recipient transaction the scanner could not settle on first sight.
# ref = "<intent_id or ->|<account_raw>|<tx_hash>"; both stores deduplicate open jobs by (kind, ref).
DEFERRED_TX_JOB = "match_tx"


class PaymentError(Exception):
    """User-facing error (message is safe to show)."""


@dataclass
class JobOutcome:
    done: bool
    retry_in: float | None = None
    note: str = ""


class PaymentEngine:
    def __init__(self, store: Store, pool: ProviderPool, settings: Settings,
                 clock: Callable[[], float] = time.time) -> None:
        self.store = store
        self.pool = pool
        self.s = settings
        self.clock = clock
        configure_finality(settings.finality_mc_margin, settings.toncenter_finalized_value)

    # ------------------------------------------------------------------ intents
    async def create_intent(self, payer: User, link: PaymentLink, amount_nano: int) -> tuple[Intent, bool]:
        """Create (or return the existing open) payment intent. Returns (intent, created)."""
        if link.status != "active":
            raise PaymentError("این لینک پرداخت غیرفعال است.")
        if payer.status == "blocked":
            raise PaymentError("حساب شما مسدود است.")
        if link.owner_user_id == payer.telegram_id:
            raise PaymentError("پرداخت به لینک خودتان مجاز نیست.")
        if link.fixed_amount_nano is not None and amount_nano != link.fixed_amount_nano:
            raise PaymentError("مبلغ این لینک ثابت است.")
        if not self.s.min_amount_nano <= amount_nano <= self.s.max_amount_nano:
            raise PaymentError("مبلغ خارج از محدودهٔ مجاز است.")
        existing = await self.store.find_open_intent(payer.telegram_id, link.id)
        if existing:
            return existing, False
        if await self.store.count_open_intents(payer.telegram_id) >= self.s.max_open_intents_per_user:
            raise PaymentError("تعداد پرداخت‌های باز شما زیاد است؛ ابتدا آن‌ها را تکمیل کنید یا منتظر انقضا بمانید.")
        owner = await self.store.get_user(link.owner_user_id)
        now = self.clock()
        for _ in range(5):
            code = new_tracking_code()
            intent = Intent(
                id=str(uuid.uuid4()), tracking_code=code, comment=code, recipient_user_id=link.owner_user_id,
                recipient_address_raw=link.recipient_address_raw, amount_nano=amount_nano,
                status=S.CREATED.value, link_id=link.id, payer_user_id=payer.telegram_id,
                network=self.s.network_id, payer_name_snapshot=payer.tg_name,
                payer_username_snapshot=payer.username,
                recipient_name_snapshot=(owner.display_name if owner else None),
                expires_at=now + self.s.intent_ttl_seconds)
            try:
                return await self.store.create_intent(intent, actor=f"user:{payer.telegram_id}"), True
            except DuplicateError:
                continue
        raise PaymentError("ایجاد کد پیگیری ممکن نشد؛ دوباره تلاش کنید.")

    def external_links(self, intent: Intent) -> dict[str, str]:
        addr = parse_address(intent.recipient_address_raw)[0].friendly(bounceable=True)
        q = f"amount={intent.amount_nano}&text={intent.comment}"
        return {"ton": f"ton://transfer/{addr}?{q}",
                "tonkeeper": f"https://app.tonkeeper.com/transfer/{addr}?{q}"}

    # ------------------------------------------------------- widget: prepare tx
    async def prepare_widget_transaction(self, user_id: int, tracking: str) -> dict[str, Any]:
        """Answer for request('p:<code>'): a fresh TON Connect-format transaction, or an error code."""
        if not TRACKING_RE.match(tracking):
            return {"error": "bad_ref"}
        it = await self.store.get_intent_by_tracking(tracking)
        if it is None or it.payer_user_id != user_id:
            return {"error": "not_found"}
        now = self.clock()
        if it.status not in (S.CREATED.value, S.AWAITING_PAYMENT.value):
            return {"error": "state", "status": it.status}
        if now >= it.expires_at - self.s.expiry_grace_seconds:
            return {"error": "expired"}
        valid_until = it.tx_valid_until
        if valid_until is None or now >= valid_until - 15:
            if valid_until is not None:
                # A previous attempt expired. It may still have been executed (lost sent_transaction update),
                # so a new attempt is issued only after the recipient account was scanned past its expiry.
                if await self.store.list_sent_reports(it.id):
                    return {"error": "checking"}
                cur = await self.store.get_cursor(it.recipient_address_raw)
                if cur is None or cur.scanned_until < valid_until + self.s.expiry_grace_seconds:
                    return {"error": "checking"}
            new_vu = int(min(now + self.s.tx_valid_seconds, it.expires_at - self.s.expiry_grace_seconds))
            reserved = await self.store.reserve_attempt(it.id, valid_until, new_vu, now)
            if reserved is None:
                it2 = await self.store.get_intent(it.id)
                if it2 is None or it2.tx_valid_until is None:
                    return {"error": "busy"}
                it = it2
            else:
                it = reserved
        if it.tx_valid_until is None:
            return {"error": "busy"}
        addr = parse_address(it.recipient_address_raw)[0].friendly(bounceable=True)
        tx = {"valid_until": it.tx_valid_until, "network": self.s.network_id,
              "messages": [{"address": addr, "amount": str(it.amount_nano),
                            "payload": build_comment_payload(it.comment)}]}
        return {"transaction": tx}

    # ------------------------------------------------------ widget: sent_transaction
    async def report_sent_transaction(self, user_id: int, tracking: str, msg_hash: str,
                                      wallet_address: str, query_id: str | None) -> str:
        """Persist a Telegram-reported submission and schedule its verification. Returns the answer."""
        mh = (msg_hash or "").strip().lower()
        if not MSG_HASH_RE.match(mh):
            log.warning("sent_transaction with malformed msg_hash", extra={"ctx": {"user": user_id}})
            return "error:bad_hash"
        if not TRACKING_RE.match(tracking):
            return "error:bad_ref"
        it = await self.store.get_intent_by_tracking(tracking)
        if it is None or it.payer_user_id != user_id:
            await self.store.log_reconciliation(None, None, "sent_report_rejected", "unknown_or_foreign_intent",
                                                {"user": user_id, "tracking": tracking, "msg_hash": mh})
            return "error:not_found"
        try:
            wallet_raw = parse_address(wallet_address)[0].raw
        except AddressError:
            return "error:bad_wallet"
        now = self.clock()
        report, created = await self.store.record_sent_report(it.id, user_id, mh, wallet_raw, query_id, now)
        if report.intent_id != it.id:
            return "error:hash_reused"
        if created:
            await self.store.transition(it.id, S.SUBMITTED.value, "sent_transaction received from Telegram",
                                        f"user:{user_id}",
                                        expected={S.AWAITING_PAYMENT.value, S.CREATED.value})
            await self.store.enqueue_job("verify_report", str(report.id), now + 2, created_at=now)
            await self.store.add_wallet_observation(user_id, wallet_raw, "widget_sent_transaction", it.id, None)
        return "pending"

    async def status_answer(self, user_id: int, tracking: str) -> dict[str, Any]:
        it = await self.store.get_intent_by_tracking(tracking) if TRACKING_RE.match(tracking) else None
        if it is None or user_id not in (it.payer_user_id, it.recipient_user_id):
            return {"error": "not_found"}
        return {"status": it.status, "tx": it.matched_tx_hash}

    @staticmethod
    def chat_data(it: Intent) -> str:
        data = {"r": it.tracking_code, "s": it.status, "a": str(it.amount_nano)}
        if it.matched_tx_hash:
            data["t"] = it.matched_tx_hash[:16]
        return json.dumps(data, separators=(",", ":"))

    # -------------------------------------------------------------- verification
    async def run_job(self, job: Job) -> JobOutcome:
        """Dispatch one durable job (worker and tests use the same entry point)."""
        if job.kind == "verify_report":
            return await self.verify_report(int(job.ref), since=job.created_at)
        if job.kind == DEFERRED_TX_JOB:
            return await self.match_deferred_tx(job.ref, job.created_at)
        return JobOutcome(True, note=f"unknown job kind {job.kind}")

    async def _retry_or_escalate(self, rep: Any, it: Intent, now: float, started: float, retry_in: float,
                                 reason: str) -> JobOutcome:
        """Retry an unresolved verification; after ``report_review_after_seconds`` hand it to an admin.

        Escalation never credits anything: it moves the order to manual review (admin alert) and closes the
        report. An admin "recheck" re-opens the report; the scanner keeps recording any later transfer.
        """
        age = now - started
        if age < self.s.report_review_after_seconds:
            return JobOutcome(False, retry_in, reason)
        v = Verdict(Outcome.NEEDS_REVIEW, f"verification unresolved after {int(age)}s: {reason}")
        res = await self.store.apply_verdict(it.id, None, v, attested=True, allow_comment_only=False, actor="worker",
                                             admin_ids=self.s.admin_ids, report_id=rep.id,
                                             ext_msg_hash=rep.msg_hash, now=now)
        await self.store.log_reconciliation(it.id, None, "verify_report", "escalated_to_review",
                                            {"reason": reason, "msg_hash": rep.msg_hash, "age_seconds": int(age)})
        return JobOutcome(True, note=f"escalated to manual review: {reason} ({res.note})")

    async def verify_report(self, report_id: int, since: float | None = None) -> JobOutcome:
        """Verify one Telegram-reported submission on-chain.

        ``since`` is the creation time of the job running it. An admin recheck creates a new job, so the
        escalation window restarts from the recheck instead of the original (possibly hours-old) report.
        """
        rep = await self.store.get_sent_report(report_id)
        if rep is None:
            return JobOutcome(True, note="report missing")
        if rep.status != "pending":
            return JobOutcome(True, note=f"report already {rep.status}")
        it = await self.store.get_intent(rep.intent_id)
        if it is None:
            return JobOutcome(True, note="intent missing")
        now = self.clock()
        started = max(rep.received_at, since or 0.0)
        age = now - started
        try:
            sender_txs, prov = await self.pool.call("transactions_by_message", rep.msg_hash, "in",
                                                    finality_capable=True)
        except AllProvidersFailed as exc:
            await self.store.log_reconciliation(it.id, None, "lookup_sender", "providers_failed", {"error": str(exc)})
            return await self._retry_or_escalate(rep, it, now, started, 60, "providers unavailable (sender lookup)")
        stx = self._pick_sender(sender_txs, rep.msg_hash)
        if stx is None:
            vu = it.tx_valid_until or int(rep.received_at)
            if now > vu + self.s.expiry_grace_seconds + 600:
                # The external message can no longer be accepted (valid_until passed long ago) and the indexer
                # still has no transaction for it: the transfer was never executed.
                await self.store.set_report_status(rep.id, "failed", "external message not found on-chain after expiry")
                await self.store.log_reconciliation(it.id, prov, "lookup_sender", "not_found_after_expiry",
                                                    {"msg_hash": rep.msg_hash})
                return JobOutcome(True, note="not found after expiry")
            return await self._retry_or_escalate(rep, it, now, started, self._backoff(age), "sender tx not indexed yet")
        sc = evaluate_sender(stx, wallet_raw=rep.wallet_address_raw, msg_hash_hex=rep.msg_hash,
                             recipient_raw=it.recipient_address_raw)
        if not sc.ok:
            if sc.outcome in (Outcome.NOT_FINAL, Outcome.INSUFFICIENT_DATA):
                return await self._retry_or_escalate(rep, it, now, started, self._backoff(age), sc.reason)
            res = await self.store.apply_verdict(it.id, None, Verdict(sc.outcome, sc.reason), attested=True,
                                                 allow_comment_only=self.s.allow_comment_only_confirmation,
                                                 actor="worker", admin_ids=self.s.admin_ids, report_id=rep.id,
                                                 ext_msg_hash=rep.msg_hash, now=now)
            await self.store.log_reconciliation(it.id, prov, "sender_check", sc.outcome.value,
                                                {"reason": sc.reason, "sender_tx": stx.hash_hex})
            return JobOutcome(True, note=res.note)
        out_msg = sc.out_msg
        if out_msg is None or out_msg.hash_hex is None:  # evaluate_sender guarantees this; never rely on assert
            return await self._retry_or_escalate(rep, it, now, started, self._backoff(age), "outgoing message hash missing")
        try:
            rtxs, prov2 = await self.pool.call("transactions_by_message", out_msg.hash_hex, "in",
                                               finality_capable=True)
        except AllProvidersFailed as exc:
            await self.store.log_reconciliation(it.id, None, "lookup_recipient", "providers_failed", {"error": str(exc)})
            return await self._retry_or_escalate(rep, it, now, started, 60, "providers unavailable (recipient lookup)")
        rtx = next((t for t in rtxs if same_address(t.account_raw, it.recipient_address_raw)
                    and t.in_msg is not None and t.in_msg.hash_hex == out_msg.hash_hex), None)
        if rtx is None:
            if age > 3600:
                v = Verdict(Outcome.NEEDS_REVIEW, "outgoing message was not delivered to the recipient within 1h")
                await self.store.apply_verdict(it.id, None, v, attested=True, allow_comment_only=False,
                                               actor="worker", admin_ids=self.s.admin_ids, report_id=rep.id,
                                               now=now)
                return JobOutcome(True, note=v.reason)
            return JobOutcome(False, self._backoff(age), "recipient tx not indexed yet")
        verdict = evaluate_incoming(rtx, Expected(it.recipient_address_raw, it.amount_nano, it.comment,
                                                  sender_raw=rep.wallet_address_raw))
        if verdict.retry:
            return await self._retry_or_escalate(rep, it, now, started, self._backoff(age), verdict.reason)
        if verdict.is_payment and self.s.confirmation_quorum >= 2:
            ok = await self._quorum(rtx, prov2)
            if ok is None:
                return await self._retry_or_escalate(rep, it, now, started, 120, "second provider unavailable for quorum")
            if not ok:
                verdict = Verdict(Outcome.NEEDS_REVIEW, "providers disagree about the transaction",
                                  verdict.received_nano, verdict.sender_raw)
        res = await self.store.apply_verdict(it.id, rtx, verdict, attested=True,
                                             allow_comment_only=self.s.allow_comment_only_confirmation,
                                             actor="worker", admin_ids=self.s.admin_ids, report_id=rep.id,
                                             ext_msg_hash=rep.msg_hash, now=now)
        await self.store.log_reconciliation(it.id, prov2, "verify_report", verdict.outcome.value,
                                            {"tx": rtx.hash_hex, "sender_tx": stx.hash_hex, "note": res.note})
        return JobOutcome(True, note=res.note)

    async def _quorum(self, tx: ChainTx, used: str) -> bool | None:
        try:
            other, _ = await self.pool.call("transaction_by_hash", tx.hash_hex, exclude={used})
        except AllProvidersFailed:
            return None
        if other is None:
            return None
        return consistent(tx, other)

    @staticmethod
    def _pick_sender(txs: list[ChainTx], msg_hash: str) -> ChainTx | None:
        for t in txs:
            m = t.in_msg
            if m is not None and m.is_external_in and msg_hash in (m.hash_hex, m.hash_norm_hex):
                return t
        return None

    @staticmethod
    def _backoff(age: float) -> float:
        if age < 60:
            return 3
        if age < 600:
            return 15
        if age < 3600:
            return 60
        return 300

    async def recheck_intent(self, intent_id: str, actor: int) -> str:
        """Admin action: re-queue verification of every report and rescan the recipient account."""
        it = await self.store.get_intent(intent_id)
        if it is None:
            return "not found"
        now = self.clock()
        for r in await self.store.list_sent_reports(intent_id):
            if r.status != "matched":
                await self.store.set_report_status(r.id, "pending", "recheck requested by admin")
                await self.store.enqueue_job("verify_report", str(r.id), now, created_at=now)
        await self.scan_account(it.recipient_address_raw)
        await self.store.audit(actor, "payment.recheck", "payment", intent_id, {})
        return "queued"

    # -------------------------------------------------------------- scanning
    async def scan_account(self, account_raw: str, *, max_pages: int = 5, page: int = 50) -> int:
        """Read new final transactions of a recipient account (cursor by logical time) and match them."""
        now = self.clock()
        cur = await self.store.get_cursor(account_raw)
        if cur is None:
            # Lazy init covers the lifetime of any open intent; links create their cursor up front.
            cur = Cursor(account_raw, 0, None, min_utime=int(now - self.s.intent_ttl_seconds - 3600))
        processed = 0
        complete = False
        prov: str | None = None
        for _ in range(max_pages):
            try:
                txs, prov = await self.pool.call("account_transactions", account_raw, cur.last_lt, page,
                                                  cur.min_utime if cur.last_lt == 0 else None,
                                                  finality_capable=True)
            except AllProvidersFailed as exc:
                await self.store.log_reconciliation(None, None, "scan", "providers_failed",
                                                    {"account": account_raw, "error": str(exc)})
                await self.store.save_cursor(cur)
                return processed
            stopped = False
            for tx in sorted(txs, key=lambda t: t.lt):
                if not tx.is_final():
                    stopped = True  # never move the cursor past a non-final transaction
                    break
                if tx.utime >= cur.min_utime:
                    await self._process_incoming(tx, account_raw, now)
                cur.last_lt, cur.last_tx_hash = tx.lt, tx.hash_hex
                processed += 1
                await self.store.save_cursor(cur)
            if stopped:
                break
            if len(txs) < page:
                complete = True
                break
        if complete and prov is not None:
            await self._advance_scanned_until(cur, account_raw, prov, now)
        await self.store.save_cursor(cur)
        return processed

    async def _advance_scanned_until(self, cur: Cursor, account_raw: str, prov: str, now: float) -> None:
        """Mark the account as read up to the time the *same* indexer had committed, minus a margin.

        Using the server clock here (v1.0.0) over-stated coverage whenever the indexer lagged, which could
        expire an order or issue a new widget attempt before a late transfer was visible.
        """
        others = {h.name for h in self.pool.handles if h.name != prov}
        try:
            (_seq, head_utime), _ = await self.pool.call("masterchain_head", finality_capable=True, exclude=others)
        except AllProvidersFailed as exc:
            await self.store.log_reconciliation(None, prov, "scan", "head_unavailable",
                                                {"account": account_raw, "error": str(exc)})
            return  # coverage not advanced: expiry and new attempts keep waiting (fail closed)
        lag = now - head_utime
        if lag > 60:
            await self.store.log_reconciliation(None, prov, "scan", "indexer_lagging",
                                                {"account": account_raw, "lag_seconds": int(lag)})
        await self.store.set_setting("indexer_lag_seconds", {"provider": prov, "lag": int(lag), "at": now})
        covered = min(now - 5, head_utime - self.s.indexer_lag_margin_seconds)
        cur.scanned_until = max(cur.scanned_until, covered)

    async def _defer_tx(self, intent_id: str | None, account_raw: str, tx: ChainTx, now: float, why: str) -> None:
        """Persist a durable re-read of ``tx`` before the scan cursor moves past it."""
        await self.store.enqueue_job(DEFERRED_TX_JOB, f"{intent_id or '-'}|{account_raw}|{tx.hash_hex}", now + 10,
                                     created_at=now)
        await self.store.log_reconciliation(intent_id, tx.provider, "scan", "deferred",
                                            {"tx": tx.hash_hex, "account": account_raw, "reason": why})

    async def _process_incoming(self, tx: ChainTx, account_raw: str, now: float, *,
                                deferred_since: float | None = None) -> str:
        """Match one final transaction of a recipient account. Evidence is never dropped silently.

        Returns "done", "deferred" (scanner path: a durable job will re-read the transaction) or "retry"
        (job path only: try again later). ``deferred_since`` is set when called from that job.
        """
        in_job = deferred_since is not None
        age = now - deferred_since if deferred_since is not None else 0.0
        m = tx.in_msg
        if m is None:
            if not in_job:
                await self._defer_tx(None, account_raw, tx, now, "incoming message missing in provider data")
                return "deferred"
            if age < self.s.incomplete_data_review_seconds:
                return "retry"
            await self.store.log_reconciliation(None, tx.provider, "deferred_tx", "no_in_msg",
                                                {"tx": tx.hash_hex, "account": account_raw})
            return "done"
        if m.is_external_in or m.source_raw is None or m.bounced:
            return "done"  # outgoing tx of the recipient, or a bounce: not a payment
        if await self.store.get_tx(tx.hash_hex):
            return "done"
        comment = normalize_comment(m.comment)
        it = await self.store.get_intent_by_comment(comment) if comment and TRACKING_RE.match(comment) else None
        recipient_user = await self.store.recipient_user_for_account(account_raw)
        by_wallet = False
        if it is None and not (comment and TRACKING_RE.match(comment)):
            # No tracking code: attribute only by IDENTITY, never by amount/time. The sender must be a wallet
            # whose control a user proved in the bot, and that user must have exactly one open order to this
            # recipient address. Anything ambiguous stays anonymous for review.
            candidates: list[Intent] = []
            for owner in await self.store.verified_wallet_owners(m.source_raw):
                candidates += await self.store.open_intents_for(owner, account_raw)
            if len(candidates) == 1:
                it, by_wallet = candidates[0], True
        if it is None:
            reason = "no comment" if not comment else ("unknown tracking code" if comment and TRACKING_RE.match(comment)
                                                       else "comment is not a tracking code")
            await self.store.record_unsolicited(tx, recipient_user, f"anonymous: {reason}", self.s.admin_ids,
                                                alert=bool(comment and TRACKING_RE.match(comment)), now=now)
            return "done"
        if not same_address(it.recipient_address_raw, account_raw):
            await self.store.record_unsolicited(
                tx, recipient_user, f"anonymous: tracking code {it.tracking_code} belongs to another recipient",
                self.s.admin_ids, alert=True, now=now)
            return "done"
        pending = [r for r in await self.store.list_sent_reports(it.id) if r.status == "pending"]
        if pending:
            # Let the Telegram-attested path settle first, but never lose this transfer: it may be a second
            # payment (another wallet, Tonkeeper link, retry) and not the widget transaction at all.
            if not in_job:
                for r in pending:
                    await self.store.enqueue_job("verify_report", str(r.id), now, created_at=now)
                await self._defer_tx(it.id, account_raw, tx, now, "widget verification pending for this order")
                return "deferred"
            if age < self.s.deferred_wait_seconds:
                return "retry"
            # Waited long enough: record it unattested. If the widget later proves this transaction, the
            # payer identity is upgraded (plan_apply "upgrade"); otherwise it is a duplicate or a review case.
        verdict = evaluate_incoming(tx, Expected(it.recipient_address_raw, it.amount_nano,
                                                 None if by_wallet else it.comment))
        if verdict.retry:
            if not in_job:
                await self._defer_tx(it.id, account_raw, tx, now, verdict.reason)
                return "deferred"
            if age < self.s.incomplete_data_review_seconds:
                return "retry"
            verdict = Verdict(Outcome.NEEDS_REVIEW, f"provider data still incomplete after re-reads: {verdict.reason}",
                              m.value_nano, m.source_raw)
        owners = await self.store.verified_wallet_owners(m.source_raw)
        wallet_verified = it.payer_user_id is not None and it.payer_user_id in owners
        await self.store.apply_verdict(it.id, tx, verdict, attested=False,
                                       allow_comment_only=self.s.allow_comment_only_confirmation,
                                       actor="scanner", admin_ids=self.s.admin_ids, now=now,
                                       wallet_verified=wallet_verified)
        return "done"

    async def match_deferred_tx(self, ref: str, since: float) -> JobOutcome:
        """Job: re-read one deferred recipient transaction and settle it (record, attribute or review)."""
        parts = ref.split("|")
        if len(parts) != 3 or not MSG_HASH_RE.match(parts[2]):
            return JobOutcome(True, note="malformed deferred-tx ref")
        intent_id, account_raw, tx_hash = parts
        now = self.clock()
        age = now - since
        if await self.store.get_tx(tx_hash):
            return JobOutcome(True, note="already recorded")
        if intent_id != "-" and age < self.s.deferred_wait_seconds:
            reports = await self.store.list_sent_reports(intent_id)
            if any(r.status == "pending" for r in reports):
                return JobOutcome(False, 60, "waiting for widget verification of this order")
        try:
            tx, prov = await self.pool.call("transaction_by_hash", tx_hash, finality_capable=True)
        except AllProvidersFailed as exc:
            await self.store.log_reconciliation(None if intent_id == "-" else intent_id, None, "deferred_tx",
                                                "providers_failed", {"tx": tx_hash, "error": str(exc)})
            return JobOutcome(False, 60, "providers unavailable")
        if tx is None or not same_address(tx.account_raw, account_raw) or not tx.is_final():
            if age >= self.s.incomplete_data_review_seconds and intent_id != "-":
                it = await self.store.get_intent(intent_id)
                if it is not None and it.status != "manual_review":
                    await self.store.apply_verdict(
                        intent_id, None, Verdict(Outcome.NEEDS_REVIEW,
                                                 f"transaction {tx_hash} seen by the scanner cannot be re-read"),
                        attested=False, allow_comment_only=False, actor="worker", admin_ids=self.s.admin_ids,
                        now=now)
            return JobOutcome(False, max(self._backoff(age), 60), "transaction not readable yet")
        result = await self._process_incoming(tx, account_raw, now, deferred_since=since)
        if result == "retry":
            return JobOutcome(False, max(self._backoff(age), 60), "deferred transaction not settled yet")
        await self.store.log_reconciliation(None if intent_id == "-" else intent_id, prov, "deferred_tx", result,
                                            {"tx": tx_hash})
        return JobOutcome(True, note=f"deferred tx {result}")

    # -------------------------------------------------------------- expiry
    async def sweep_expired(self) -> int:
        now = self.clock()
        n = 0
        for it in await self.store.list_expirable(now):
            reports = await self.store.list_sent_reports(it.id)
            if any(r.status == "pending" for r in reports):
                continue  # verification still running; never expire on a timeout alone
            if await self.store.has_open_job(DEFERRED_TX_JOB, f"{it.id}|"):
                continue  # a transfer for this order was seen on-chain and is still being settled
            deadline = max(it.expires_at, (it.tx_valid_until or 0) + self.s.expiry_grace_seconds)
            if now < deadline:
                continue
            cur = await self.store.get_cursor(it.recipient_address_raw)
            if cur is None or cur.scanned_until < deadline:
                continue  # chain not yet checked past the deadline
            note = [("payer_notice", it.payer_user_id), ("widget_update", it.payer_user_id)] if it.payer_user_id else []
            done = await self.store.transition(
                it.id, S.EXPIRED.value, "expired: no matching transfer found on-chain after deadline", "worker",
                expected={s.value for s in OPEN}, notify=[(k, u, "") for k, u in note if u is not None])
            if done:
                n += 1
        return n
