"""In-memory Store used by unit tests. Mirrors PostgreSQL constraints (unique keys, CAS, single-use)."""
from __future__ import annotations

import asyncio
import copy
import itertools
import time
import uuid
from typing import Any

from ..payments.states import OPEN, REQUIRES_TX, PaymentStatus as S, assert_transition
from ..payments.verifier import Verdict
from ..ton.models import ChainTx
from .base import DuplicateError, Store
from .common import audience, plan_apply
from .models import (ApplyResult, ProviderRow, Challenge, Cursor, Intent, Job, Notification, PaymentEvent, PaymentLink,
                     SentReport, StoredTx, User, Wallet)


def _c(x: Any) -> Any:
    return copy.deepcopy(x)


class MemoryStore(Store):
    def __init__(self, clock: Any = time.time) -> None:
        self.clock = clock
        self.lock = asyncio.Lock()
        self.ids = itertools.count(1)
        self.updates: dict[int, str] = {}
        self.users: dict[int, User] = {}
        self.states: dict[int, tuple[str | None, dict[str, Any], float]] = {}
        self.wallets: dict[int, Wallet] = {}
        self.observations: list[dict[str, Any]] = []
        self.challenges: dict[str, Challenge] = {}
        self.links: dict[int, PaymentLink] = {}
        self.intents: dict[str, Intent] = {}
        self.events: list[PaymentEvent] = []
        self.reports: dict[int, SentReport] = {}
        self.txs: dict[str, StoredTx] = {}
        self.cursors: dict[str, Cursor] = {}
        self.jobs: dict[int, Job] = {}
        self.notifs: dict[int, Notification] = {}
        self.audits: list[dict[str, Any]] = []
        self.settings: dict[str, Any] = {}
        self.recon: list[dict[str, Any]] = []
        self.providers: dict[int, ProviderRow] = {}
        self.sys_events: list[dict[str, Any]] = []

    # ---- updates
    async def begin_update(self, update_id: int, kind: str, user_id: int | None) -> bool:
        async with self.lock:
            st = self.updates.get(update_id)
            if st == "done":
                return False
            self.updates[update_id] = "processing"
            return True

    async def finish_update(self, update_id: int, ok: bool, error: str | None = None) -> None:
        async with self.lock:
            self.updates[update_id] = "done" if ok else "failed"

    # ---- users
    async def upsert_user(self, telegram_id: int, username: str | None, first_name: str | None,
                          last_name: str | None) -> User:
        async with self.lock:
            now = self.clock()
            u = self.users.get(telegram_id)
            if u is None:
                u = User(telegram_id, username, first_name, last_name, created_at=now, updated_at=now)
                self.users[telegram_id] = u
            else:
                u.username, u.first_name, u.last_name, u.updated_at = username, first_name, last_name, now
            return _c(u)

    async def get_user(self, telegram_id: int) -> User | None:
        return _c(self.users.get(telegram_id))

    async def register_user(self, telegram_id: int, display_name: str) -> User:
        async with self.lock:
            u = self.users[telegram_id]
            u.display_name = display_name
            if not u.registered:
                u.registered, u.registered_at = True, self.clock()
            return _c(u)

    async def set_user_status(self, telegram_id: int, status: str) -> None:
        async with self.lock:
            self.users[telegram_id].status = status

    async def set_bot_blocked(self, telegram_id: int, blocked: bool) -> None:
        async with self.lock:
            if telegram_id in self.users:
                self.users[telegram_id].bot_blocked = blocked

    async def set_user_state(self, telegram_id: int, state: str | None, data: dict[str, Any] | None = None,
                             ttl: float = 900) -> None:
        self.states[telegram_id] = (state, dict(data or {}), self.clock() + ttl)

    async def get_user_state(self, telegram_id: int) -> tuple[str | None, dict[str, Any]]:
        st = self.states.get(telegram_id)
        if not st or st[2] < self.clock():
            return None, {}
        return st[0], dict(st[1])

    # ---- wallets
    async def add_wallet(self, user_id: int, address_raw: str, address_friendly: str, *, label: str | None,
                         status: str, method: str, public_key_hex: str | None = None) -> Wallet:
        async with self.lock:
            for w in self.wallets.values():
                if w.user_id == user_id and w.address_raw == address_raw:
                    if w.status == "removed":
                        w.status = status
                    if status == "verified":
                        w.status, w.method, w.verified_at = status, method, self.clock()
                        w.public_key_hex = public_key_hex or w.public_key_hex
                    if label:
                        w.label = label
                    return _c(w)
            has_default = any(w.user_id == user_id and w.is_default and w.status != "removed"
                              for w in self.wallets.values())
            w = Wallet(next(self.ids), user_id, address_raw, address_friendly, label, status, method,
                       public_key_hex, not has_default, self.clock(),
                       self.clock() if status == "verified" else None)
            self.wallets[w.id] = w
            return _c(w)

    async def list_wallets(self, user_id: int, include_removed: bool = False) -> list[Wallet]:
        return [_c(w) for w in self.wallets.values()
                if w.user_id == user_id and (include_removed or w.status != "removed")]

    async def get_wallet(self, wallet_id: int) -> Wallet | None:
        return _c(self.wallets.get(wallet_id))

    async def set_default_wallet(self, user_id: int, wallet_id: int) -> bool:
        async with self.lock:
            w = self.wallets.get(wallet_id)
            if not w or w.user_id != user_id or w.status == "removed":
                return False
            for x in self.wallets.values():
                if x.user_id == user_id:
                    x.is_default = x.id == wallet_id
            return True

    async def remove_wallet(self, user_id: int, wallet_id: int) -> bool:
        async with self.lock:
            w = self.wallets.get(wallet_id)
            if not w or w.user_id != user_id:
                return False
            w.status, w.is_default = "removed", False
            return True

    async def add_wallet_observation(self, user_id: int, address_raw: str, source: str, intent_id: str,
                                     tx_hash: str | None) -> None:
        async with self.lock:
            key = (user_id, address_raw, intent_id)
            if not any((o["user_id"], o["address_raw"], o["intent_id"]) == key for o in self.observations):
                self.observations.append({"user_id": user_id, "address_raw": address_raw, "source": source,
                                          "intent_id": intent_id, "tx_hash": tx_hash, "at": self.clock()})

    async def list_wallet_observations(self, user_id: int) -> list[dict[str, Any]]:
        return [dict(o) for o in self.observations if o["user_id"] == user_id]

    # ---- challenges
    async def create_challenge(self, ch: Challenge) -> Challenge:
        async with self.lock:
            if ch.id in self.challenges:
                raise DuplicateError("challenge id")
            self.challenges[ch.id] = _c(ch)
            return _c(ch)

    async def get_challenge(self, challenge_id: str) -> Challenge | None:
        return _c(self.challenges.get(challenge_id))

    async def set_challenge_message(self, challenge_id: str, chat_id: int, message_id: int) -> None:
        c = self.challenges.get(challenge_id)
        if c:
            c.chat_id, c.message_id = chat_id, message_id

    async def consume_challenge_verify_wallet(self, challenge_id: str, user_id: int, now: float,
                                              address_raw: str, address_friendly: str,
                                              public_key_hex: str | None, method: str = "sign_data") -> Wallet | None:
        async with self.lock:
            c = self.challenges.get(challenge_id)
            if c is None or c.user_id != user_id or c.used_at is not None or c.expires_at <= now:
                return None
            c.used_at, c.result = now, "verified"
        return await self.add_wallet(user_id, address_raw, address_friendly, label=None, status="verified",
                                     method=method, public_key_hex=public_key_hex)

    async def create_micropay_challenge(self, ch: Challenge, now: float) -> tuple[Challenge, str]:
        async with self.lock:
            for x in self.challenges.values():
                if (x.purpose == "micro_payment" and x.address_raw == ch.address_raw and x.used_at is None
                        and x.expires_at > now):
                    return _c(x), ("existing" if x.user_id == ch.user_id else "busy")
            if ch.id in self.challenges:
                raise DuplicateError("challenge id")
            self.challenges[ch.id] = _c(ch)
            return _c(ch), "created"

    async def fail_challenge(self, challenge_id: str, result: str) -> None:
        c = self.challenges.get(challenge_id)
        if c and c.used_at is None:
            c.result = result[:300]

    # ---- links
    async def create_link(self, link: PaymentLink) -> PaymentLink:
        async with self.lock:
            if any(x.code == link.code for x in self.links.values()):
                raise DuplicateError("link code")
            link = _c(link)
            link.id = next(self.ids)
            link.created_at = self.clock()
            self.links[link.id] = link
            return _c(link)

    async def get_link_by_code(self, code: str) -> PaymentLink | None:
        return _c(next((x for x in self.links.values() if x.code == code), None))

    async def get_link(self, link_id: int) -> PaymentLink | None:
        return _c(self.links.get(link_id))

    async def list_links(self, owner_user_id: int) -> list[PaymentLink]:
        return [_c(x) for x in sorted(self.links.values(), key=lambda v: -v.id)
                if x.owner_user_id == owner_user_id and x.status != "deleted"]

    async def set_link_status(self, link_id: int, owner_user_id: int | None, status: str) -> bool:
        async with self.lock:
            x = self.links.get(link_id)
            if not x or (owner_user_id is not None and x.owner_user_id != owner_user_id):
                return False
            x.status = status
            return True

    # ---- intents
    def _event(self, intent_id: str, frm: str | None, to: str, reason: str | None, actor: str) -> None:
        self.events.append(PaymentEvent(intent_id, frm, to, reason, actor, self.clock()))

    def _check_row(self, it: Intent) -> None:
        if S(it.status) in REQUIRES_TX and not it.matched_tx_hash:
            raise AssertionError(f"CHECK violated: {it.status} requires matched_tx_hash")

    async def create_intent(self, intent: Intent, actor: str) -> Intent:
        async with self.lock:
            for x in self.intents.values():
                if x.tracking_code == intent.tracking_code or x.comment == intent.comment:
                    raise DuplicateError("tracking code / comment")
            intent = _c(intent)
            if not intent.id:
                intent.id = str(uuid.uuid4())
            intent.created_at = intent.updated_at = self.clock()
            self._check_row(intent)
            self.intents[intent.id] = intent
            self._event(intent.id, None, intent.status, "created", actor)
            return _c(intent)

    async def get_intent(self, intent_id: str) -> Intent | None:
        return _c(self.intents.get(intent_id))

    async def get_intent_by_tracking(self, tracking_code: str) -> Intent | None:
        return _c(next((x for x in self.intents.values() if x.tracking_code == tracking_code), None))

    async def get_intent_by_comment(self, comment: str) -> Intent | None:
        return _c(next((x for x in self.intents.values() if x.comment == comment and x.parent_id is None), None))

    async def find_open_intent(self, payer_user_id: int, link_id: int) -> Intent | None:
        return _c(next((x for x in self.intents.values() if x.payer_user_id == payer_user_id
                        and x.link_id == link_id and S(x.status) in OPEN), None))

    async def count_open_intents(self, payer_user_id: int) -> int:
        return sum(1 for x in self.intents.values() if x.payer_user_id == payer_user_id and S(x.status) in OPEN)

    async def reserve_attempt(self, intent_id: str, expected_valid_until: int | None, new_valid_until: int,
                              now: float) -> Intent | None:
        async with self.lock:
            it = self.intents.get(intent_id)
            if it is None or it.tx_valid_until != expected_valid_until:
                return None
            if it.status not in (S.CREATED.value, S.AWAITING_PAYMENT.value):
                return None
            it.tx_valid_until, it.attempt_no, it.updated_at = new_valid_until, it.attempt_no + 1, now
            if it.status == S.CREATED.value:
                self._event(it.id, it.status, S.AWAITING_PAYMENT.value, "transaction issued", "bot")
                it.status = S.AWAITING_PAYMENT.value
            it.version += 1
            return _c(it)

    async def set_widget_message(self, intent_id: str, chat_id: int, message_id: int) -> None:
        async with self.lock:
            it = self.intents[intent_id]
            it.widget_chat_id, it.widget_message_id = chat_id, message_id

    def _transition_locked(self, it: Intent, to_status: str, reason: str | None, actor: str) -> None:
        if it.status == to_status:
            return
        assert_transition(it.status, to_status)
        frm = it.status
        it.status, it.status_reason, it.updated_at = to_status, reason, self.clock()
        it.version += 1
        self._check_row(it)
        self._event(it.id, frm, to_status, reason, actor)

    def _notify_locked(self, intent_id: str, items: list[tuple[str, int]]) -> None:
        for kind, uid in items:
            if any(n.intent_id == intent_id and n.kind == kind and n.user_id == uid for n in self.notifs.values()):
                continue
            n = Notification(next(self.ids), intent_id, uid, kind, next_at=self.clock())
            self.notifs[n.id] = n

    async def transition(self, intent_id: str, to_status: str, reason: str | None, actor: str,
                         *, expected: set[str] | None = None, notify: list[tuple[str, int, str]] | None = None
                         ) -> Intent | None:
        async with self.lock:
            it = self.intents.get(intent_id)
            if it is None or (expected is not None and it.status not in expected):
                return None
            self._transition_locked(it, to_status, reason, actor)
            if to_status == S.SUBMITTED.value and it.submitted_at is None:
                it.submitted_at = self.clock()
            self._notify_locked(intent_id, [(k, u) for k, u, *_ in (notify or [])])
            return _c(it)

    async def list_events(self, intent_id: str) -> list[PaymentEvent]:
        return [_c(e) for e in self.events if e.intent_id == intent_id]

    async def list_expirable(self, now: float, limit: int = 100) -> list[Intent]:
        out = [x for x in self.intents.values() if S(x.status) in OPEN and x.expires_at <= now]
        return [_c(x) for x in sorted(out, key=lambda i: i.expires_at)[:limit]]

    async def list_scan_accounts(self) -> list[tuple[str, bool]]:
        accts: dict[str, bool] = {}
        for link in self.links.values():
            if link.status == "active":
                accts.setdefault(link.recipient_address_raw, False)
        for it in self.intents.values():
            if S(it.status) in OPEN or it.status == S.EXPIRED.value:
                accts[it.recipient_address_raw] = accts.get(it.recipient_address_raw, False) or S(it.status) in OPEN
        return sorted(accts.items())

    async def accept_terms(self, telegram_id: int, now: float) -> None:
        async with self.lock:
            u = self.users[telegram_id]
            u.terms_accepted_at = u.terms_accepted_at or now

    async def count_link_paid(self, link_id: int) -> int:
        return sum(1 for x in self.intents.values() if x.link_id == link_id and x.status in ("confirmed", "overpaid"))

    async def verified_wallet_owners(self, address_raw: str) -> list[int]:
        return sorted({w.user_id for w in self.wallets.values() if w.address_raw == address_raw
                       and w.status == "verified"})

    async def open_intents_for(self, payer_user_id: int, recipient_address_raw: str) -> list[Intent]:
        return [_c(x) for x in self.intents.values() if x.payer_user_id == payer_user_id and x.parent_id is None
                and x.recipient_address_raw == recipient_address_raw and S(x.status) in OPEN]

    async def list_user_payments(self, user_id: int, limit: int = 10) -> list[Intent]:
        out = [x for x in self.intents.values() if user_id in (x.payer_user_id, x.recipient_user_id)]
        return [_c(x) for x in sorted(out, key=lambda i: -i.created_at)[:limit]]

    # ---- reports
    async def record_sent_report(self, intent_id: str, user_id: int, msg_hash: str, wallet_raw: str,
                                 query_id: str | None, now: float) -> tuple[SentReport, bool]:
        async with self.lock:
            for r in self.reports.values():
                if r.msg_hash == msg_hash:
                    return _c(r), False
            r = SentReport(next(self.ids), intent_id, user_id, msg_hash, wallet_raw, query_id, now)
            self.reports[r.id] = r
            return _c(r), True

    async def get_sent_report(self, report_id: int) -> SentReport | None:
        return _c(self.reports.get(report_id))

    async def list_sent_reports(self, intent_id: str) -> list[SentReport]:
        return [_c(r) for r in self.reports.values() if r.intent_id == intent_id]

    async def set_report_status(self, report_id: int, status: str, detail: str | None) -> None:
        async with self.lock:
            r = self.reports[report_id]
            r.status, r.detail = status, detail

    # ---- chain evidence
    async def get_tx(self, tx_hash: str) -> StoredTx | None:
        return _c(self.txs.get(tx_hash))

    def _store_tx(self, tx: ChainTx, intent_id: str | None, match: str, reason: str | None,
                  ext: str | None) -> None:
        if tx.hash_hex in self.txs:
            raise DuplicateError("tx_hash")
        m = tx.in_msg
        self.txs[tx.hash_hex] = StoredTx(tx.hash_hex, tx.account_raw, tx.lt, tx.utime,
                                         m.source_raw if m else None, m.value_nano if m else None,
                                         m.comment if m else None, tx.provider, intent_id, match, reason,
                                         tx.mc_block_seqno, ext, self.clock(), tx.summary())

    async def apply_verdict(self, intent_id: str, tx: ChainTx | None, verdict: Verdict, *, attested: bool,
                            allow_comment_only: bool, actor: str, admin_ids: frozenset[int],
                            report_id: int | None = None, ext_msg_hash: str | None = None,
                            now: float, wallet_verified: bool = False) -> ApplyResult:
        async with self.lock:
            it = self.intents[intent_id]
            existing = self.txs.get(tx.hash_hex) if tx else None
            plan = plan_apply(it, existing, tx, verdict, attested=attested, allow_comment_only=allow_comment_only,
                              wallet_verified=wallet_verified)
            rep = self.reports.get(report_id) if report_id else None
            if plan.action == "conflict":
                self.recon.append({"intent_id": intent_id, "action": "conflict", "result": plan.note})
                if rep:
                    rep.status, rep.detail = "mismatch", plan.note
                return ApplyResult(False, intent_id, it.status, note=plan.note)
            if plan.action == "noop":
                if rep and verdict.is_payment:
                    rep.status = "matched"
                return ApplyResult(False, intent_id, it.status, note=plan.note)
            if plan.action == "upgrade":
                it.payer_identity = "telegram_attested"
                if plan.upgrade_to:
                    self._transition_locked(it, plan.upgrade_to, "attested by widget sent_transaction", actor)
                    it.confirmed_at = now
                    self._notify_locked(it.id, audience([("payer", "payer_receipt"), ("recipient", "recipient_receipt"),
                                                         ("payer", "widget_update")]
                                                        + ([("admins", "admin_alert")] if plan.upgrade_to == "overpaid"
                                                           else []), it, admin_ids)
                                        if plan.upgrade_to in ("confirmed", "overpaid") else
                                        audience([("payer", "payer_notice"), ("recipient", "recipient_notice")],
                                                 it, admin_ids))
                if rep:
                    rep.status = "matched"
                return ApplyResult(True, intent_id, it.status, note=plan.note)
            d = plan.decision
            if d is None:
                raise RuntimeError("verdict plan without decision")
            if plan.action == "child":
                if tx is None:
                    raise RuntimeError("duplicate plan without transaction")
                n = sum(1 for x in self.intents.values() if x.parent_id == it.id) + 1
                child = Intent(str(uuid.uuid4()), f"{it.tracking_code}-D{n}", f"{it.comment}-D{n}",
                               it.recipient_user_id, it.recipient_address_raw, it.amount_nano,
                               S.DUPLICATE.value, link_id=it.link_id, parent_id=it.id,
                               payer_user_id=it.payer_user_id, status_reason=d.reason,
                               payer_identity="telegram_attested" if attested else "unproven",
                               payer_name_snapshot=it.payer_name_snapshot,
                               payer_username_snapshot=it.payer_username_snapshot,
                               recipient_name_snapshot=it.recipient_name_snapshot,
                               sender_address_raw=verdict.sender_raw, matched_tx_hash=tx.hash_hex,
                               received_nano=verdict.received_nano, created_at=now, updated_at=now,
                               chain_time=tx.utime, provider=tx.provider, expires_at=it.expires_at)
                self._store_tx(tx, child.id, "duplicate", d.reason, ext_msg_hash)
                self.intents[child.id] = child
                self._event(child.id, None, S.DUPLICATE.value, d.reason, actor)
                self._notify_locked(child.id, audience(d.notify, child, admin_ids))
                if rep:
                    rep.status, rep.detail = "matched", "duplicate"
                return ApplyResult(True, intent_id, it.status, child_id=child.id, note=d.reason)
            if tx is not None:
                self._store_tx(tx, it.id if (d.bind_tx or d.match_status != "ignored") else None,
                               d.match_status, d.reason, ext_msg_hash)
            if d.bind_tx and tx is not None:
                it.matched_tx_hash = tx.hash_hex
                it.received_nano = verdict.received_nano
                it.sender_address_raw = verdict.sender_raw
                it.chain_time = tx.utime
                it.provider = tx.provider
            if d.identity:
                it.payer_identity = d.identity
            changed = False
            if d.new_status is not None:
                self._transition_locked(it, d.new_status.value, d.reason, actor)
                if d.new_status.value in ("confirmed", "overpaid"):
                    it.confirmed_at = now
                self._notify_locked(it.id, audience(d.notify, it, admin_ids))
                changed = True
            self._check_row(it)
            if rep:
                rep.status = "matched" if verdict.is_payment else ("failed" if verdict.outcome.value == "failed"
                                                                    else "mismatch")
                rep.detail = verdict.reason
            return ApplyResult(changed, intent_id, it.status, note=d.reason)

    async def record_unsolicited(self, tx: ChainTx, recipient_user_id: int | None, reason: str,
                                 admin_ids: frozenset[int], alert: bool, now: float) -> ApplyResult | None:
        async with self.lock:
            if tx.hash_hex in self.txs:
                return None
            m = tx.in_msg
            pid = str(uuid.uuid4())
            code = "AN" + tx.hash_hex[:24].upper()
            it = Intent(pid, code, code, recipient_user_id, tx.account_raw, m.value_nano or 0 if m else 0,
                        S.ANONYMOUS.value, payer_identity="anonymous", status_reason=reason,
                        sender_address_raw=m.source_raw if m else None, matched_tx_hash=tx.hash_hex,
                        received_nano=m.value_nano if m else None, created_at=now, updated_at=now,
                        chain_time=tx.utime, provider=tx.provider, expires_at=now)
            self._store_tx(tx, pid, "anonymous", reason, None)
            self.intents[pid] = it
            self._event(pid, None, S.ANONYMOUS.value, reason, "scanner")
            items = [("recipient", "recipient_notice")] + ([("admins", "admin_alert")] if alert else [])
            self._notify_locked(pid, audience(items, it, admin_ids))
            return ApplyResult(True, pid, it.status, note=reason)

    async def get_cursor(self, account_raw: str) -> Cursor | None:
        return _c(self.cursors.get(account_raw))

    async def save_cursor(self, cursor: Cursor) -> None:
        self.cursors[cursor.account_raw] = _c(cursor)

    async def recipient_user_for_account(self, account_raw: str) -> int | None:
        for link in sorted(self.links.values(), key=lambda x: -x.id):
            if link.recipient_address_raw == account_raw:
                return link.owner_user_id
        return None

    # ---- jobs
    async def enqueue_job(self, kind: str, ref: str, run_at: float, created_at: float | None = None) -> Job:
        async with self.lock:
            for j in self.jobs.values():
                if j.kind == kind and j.ref == ref and j.status in ("queued", "running"):
                    j.next_run_at = min(j.next_run_at, run_at)
                    return _c(j)
            j = Job(next(self.ids), kind, ref, next_run_at=run_at,
                    created_at=created_at if created_at is not None else self.clock())
            self.jobs[j.id] = j
            return _c(j)

    async def has_open_job(self, kind: str, ref_prefix: str) -> bool:
        async with self.lock:
            return any(j.kind == kind and j.ref.startswith(ref_prefix) and j.status in ("queued", "running")
                       for j in self.jobs.values())

    async def claim_jobs(self, now: float, limit: int, lease: float) -> list[Job]:
        async with self.lock:
            out = []
            for j in sorted(self.jobs.values(), key=lambda x: x.next_run_at):
                if len(out) >= limit:
                    break
                lease_free = j.status == "queued" or (j.status == "running" and (j.locked_until or 0) < now)
                if lease_free and j.next_run_at <= now:
                    j.status, j.locked_until, j.attempts = "running", now + lease, j.attempts + 1
                    out.append(_c(j))
            return out

    async def finish_job(self, job_id: int, done: bool, error: str | None, next_run_at: float | None,
                         dead: bool = False) -> None:
        async with self.lock:
            j = self.jobs[job_id]
            j.last_error = error
            j.locked_until = None
            if done:
                j.status = "done"
            elif dead:
                j.status = "dead"
            else:
                j.status, j.next_run_at = "queued", next_run_at or self.clock()

    # ---- notifications
    async def add_notifications(self, intent_id: str, items: list[tuple[str, int]]) -> None:
        async with self.lock:
            self._notify_locked(intent_id, items)

    async def due_notifications(self, now: float, limit: int) -> list[Notification]:
        return [_c(n) for n in sorted(self.notifs.values(), key=lambda n: n.id)
                if n.status == "pending" and n.next_at <= now][:limit]

    async def mark_notification(self, notif_id: int, status: str, error: str | None, next_at: float | None) -> None:
        async with self.lock:
            n = self.notifs[notif_id]
            n.status, n.last_error, n.attempts = status, error, n.attempts + 1
            if next_at is not None:
                n.next_at = next_at
            if status == "sent":
                n.sent_at = self.clock()

    # ---- audit / settings
    async def audit(self, actor: int | None, action: str, target_type: str, target_id: str | None,
                    details: dict[str, Any] | None = None) -> None:
        self.audits.append({"actor": actor, "action": action, "target_type": target_type,
                            "target_id": target_id, "details": details or {}, "at": self.clock()})

    async def get_setting(self, key: str) -> Any:
        return _c(self.settings.get(key))

    async def set_setting(self, key: str, value: Any, actor: int | None = None) -> None:
        self.settings[key] = _c(value)

    async def log_reconciliation(self, intent_id: str | None, provider: str | None, action: str, result: str,
                                 details: dict[str, Any] | None = None) -> None:
        self.recon.append({"intent_id": intent_id, "provider": provider, "action": action, "result": result,
                           "details": details or {}})

    # ---- admin (simple versions for tests)
    async def admin_search_users(self, query: str, limit: int = 10) -> list[User]:
        q = query.strip().lstrip("@").lower()
        out = [u for u in self.users.values() if (q.isdigit() and u.telegram_id == int(q))
               or (u.username or "").lower() == q]
        return [_c(u) for u in out[:limit]]

    async def admin_list_users(self, status: str, offset: int, limit: int) -> list[User]:
        return [_c(u) for u in self.users.values() if u.status == status][offset:offset + limit]

    async def admin_find_payments(self, field: str, value: str, limit: int = 10) -> list[Intent]:
        v = value.strip()
        if field == "tracking":
            out = [x for x in self.intents.values() if x.tracking_code.upper() == v.upper()]
        elif field == "tx":
            t = self.txs.get(v.lower())
            out = [self.intents[t.intent_id]] if t and t.intent_id in self.intents else []
        elif field == "msg":
            ids = {r.intent_id for r in self.reports.values() if r.msg_hash == v.lower()}
            out = [self.intents[i] for i in ids if i in self.intents]
        elif field == "user" and v.isdigit():
            out = [x for x in self.intents.values() if int(v) in (x.payer_user_id, x.recipient_user_id)]
        else:
            out = []
        return [_c(x) for x in out[:limit]]

    async def admin_list_payments(self, status: str | None, offset: int, limit: int) -> tuple[list[Intent], int]:
        out = sorted((x for x in self.intents.values() if status is None or x.status == status),
                     key=lambda i: -i.created_at)
        return [_c(x) for x in out[offset:offset + limit]], len(out)

    async def admin_counts(self) -> dict[str, Any]:
        by: dict[str, int] = {}
        for x in self.intents.values():
            by[x.status] = by.get(x.status, 0) + 1
        return {"by_status": by,
                "pending_reports": sum(1 for r in self.reports.values() if r.status == "pending"),
                "jobs_queued": sum(1 for j in self.jobs.values() if j.status in ("queued", "running")),
                "jobs_retrying": sum(1 for j in self.jobs.values() if j.status == "queued" and j.attempts > 1),
                "jobs_dead": sum(1 for j in self.jobs.values() if j.status == "dead"),
                "notif_pending": sum(1 for n in self.notifs.values() if n.status == "pending"),
                "notif_failed": sum(1 for n in self.notifs.values() if n.status.startswith("failed")),
                "errors_24h": sum(1 for e in self.sys_events if e["level"] in ("ERROR", "CRITICAL")),
                "users": len(self.users)}

    async def admin_list_jobs(self, limit: int = 15) -> list[Job]:
        return [_c(j) for j in self.jobs.values() if j.status in ("queued", "running", "dead")][:limit]

    async def admin_failed_notifications(self, limit: int = 15) -> list[Notification]:
        return [_c(n) for n in self.notifs.values() if n.status.startswith("failed")][:limit]

    async def admin_recon_logs(self, intent_id: str, limit: int = 8) -> list[dict[str, Any]]:
        return [dict(r) for r in self.recon if r.get("intent_id") == intent_id][-limit:]

    async def list_audit(self, limit: int = 20) -> list[dict[str, Any]]:
        return [dict(a) for a in self.audits[-limit:]][::-1]

    async def add_system_event(self, level: str, source: str, message: str) -> None:
        self.sys_events.append({"level": level, "source": source, "message": message, "at": self.clock()})

    async def list_system_events(self, limit: int = 20) -> list[dict[str, Any]]:
        return [dict(e) for e in self.sys_events[-limit:]][::-1]

    async def export_payments(self, since: float) -> list[dict[str, Any]]:
        return [vars(_c(x)) for x in self.intents.values() if x.created_at >= since]

    async def ping(self) -> float:
        return 0.0

    async def list_providers(self) -> list[ProviderRow]:
        return [_c(p) for p in sorted(self.providers.values(), key=lambda p: (p.role != "primary", p.priority))]

    async def get_provider(self, provider_id: int) -> ProviderRow | None:
        return _c(self.providers.get(provider_id))

    async def add_provider(self, row: ProviderRow) -> ProviderRow:
        if any(p.name == row.name for p in self.providers.values()):
            raise DuplicateError("provider name")
        row = _c(row)
        row.id = next(self.ids)
        self.providers[row.id] = row
        return _c(row)

    async def update_provider(self, provider_id: int, **fields: Any) -> None:
        p = self.providers[provider_id]
        for k, v in fields.items():
            setattr(p, k, v)

    async def delete_provider(self, provider_id: int) -> None:
        self.providers.pop(provider_id, None)

    async def provider_health(self, provider_id: int, ok: bool, error: str | None, rate_limited: bool) -> None:
        p = self.providers.get(provider_id)
        if not p:
            return
        p.total_requests += 1
        if ok:
            p.last_success_at, p.consecutive_failures = self.clock(), 0
        else:
            p.total_errors += 1
            p.consecutive_failures += 1
            p.last_error_at, p.last_error = self.clock(), error
            if rate_limited:
                p.rate_limited += 1
