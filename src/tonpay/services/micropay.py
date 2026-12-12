"""Widget-free wallet verification: the user proves control by sending a unique tiny amount FROM the wallet.

Why this proves control: a TON wallet contract only emits outgoing messages when its owner signs an
external message. So a final transaction ON the wallet's own account, triggered by an external-in message,
that sends exactly the challenge amount, can only have been made by whoever holds the wallet's key.
Incoming transfers prove nothing (anyone can send to any address) and are ignored.

Works with a plain send (no message signing, no comment field). The amount is unique per open challenge
(at most one open micro-payment challenge per address); a comment equal to the challenge code is recorded
as extra evidence when the wallet supports it, but never required. Only transactions created after the
challenge are considered, and each challenge is single-use.
"""
from __future__ import annotations

import logging
import secrets
import time
from dataclasses import dataclass
from typing import Callable

from ..config import Settings
from ..payments.codes import CHALLENGE_RE, new_challenge_id
from ..store.base import Store
from ..store.models import Challenge, Wallet
from ..ton.address import parse_address, same_address
from ..ton.comment import normalize_comment
from ..ton.models import ChainTx
from ..ton.providers.base import AllProvidersFailed, ProviderPool

log = logging.getLogger(__name__)
PURPOSE = "micro_payment"
BASE_NANO = 10_000_000 # 0.01 TON
STEP_NANO = 1_000 # 0.000001 TON: the unique part has 6 decimals, which wallet apps accept
UNIQUE_STEPS = 9_999 # amount = 0.010001 .. 0.019999 TON
CLOCK_SKEW = 60 # seconds of tolerance between our clock and block time


def new_amount_nano() -> int:
    return BASE_NANO + STEP_NANO * (1 + secrets.randbelow(UNIQUE_STEPS))

@dataclass
class MicroCheck:
    status: str # verified | pending | expired | used | not_found | unavailable
    message: str
    wallet: Wallet | None = None
    tx_hash: str | None = None

def find_proof(txs: list[ChainTx], *, address_raw: str, amount_nano: int, not_before: float) -> ChainTx | None:
    """Return the first final, successful, owner-initiated transaction of address_raw (made after
    not_before) that sends exactly amount_nano in one outgoing message."""
    for tx in sorted(txs, key=lambda t: t.lt):
        if not same_address(tx.account_raw, address_raw) or tx.utime < not_before - CLOCK_SKEW:
            continue
        m = tx.in_msg
        if m is None or not m.is_external_in:
            continue  # incoming transfer or bounce: anyone can cause it, so it proves nothing
        if not tx.is_final() or tx.aborted is not False or tx.compute_success is not True:
            continue
        if tx.action_success is False:
            continue
        if any(o.value_nano == amount_nano and not o.is_external_in for o in tx.out_msgs):
            return tx
    return None

class MicroPayVerifier:
    def __init__(self, store: Store, pool: ProviderPool, settings: Settings,
            clock: Callable[[], float] = time.time) -> None:
        self.store = store
        self.pool = pool
        self.s = settings
        self.clock = clock
    async def start(self, user_id: int, wallet: Wallet) -> tuple[Challenge, str]:
        """Create (or reuse) the challenge for ``wallet``. Status: created | existing | busy."""
        now = self.clock()
        cid = new_challenge_id()
        ch = Challenge(cid, user_id, PURPOSE, f"micro-payment proof for {wallet.address_raw}", self.s.network_id,
                  now, now + self.s.micropay_ttl_seconds, address_raw=wallet.address_raw,
                  amount_nano=new_amount_nano())
        ch, status = await self.store.create_micropay_challenge(ch, now)
        if status == "created":
            await self.store.audit(user_id, "wallet.micropay_started", "challenge", ch.id,
                              {"address": wallet.address_raw, "amount_nano": ch.amount_nano})
        return ch, status
    async def check(self, user_id: int, challenge_id: str) -> MicroCheck:
        if not CHALLENGE_RE.match(challenge_id):
            return MicroCheck("not_found", "درخواست نامعتبر")
        ch = await self.store.get_challenge(challenge_id)
        now = self.clock()
        if ch is None or ch.user_id != user_id or ch.purpose != PURPOSE or not ch.address_raw or not ch.amount_nano:
            return MicroCheck("not_found", "درخواست تأیید یافت نشد")
        if ch.used_at is not None:
            return MicroCheck("used", "این درخواست قبلاً استفاده شده است")
        try:
            txs, prov = await self.pool.call("account_transactions", ch.address_raw, 0, 50,
                                        int(ch.created_at - CLOCK_SKEW), finality_capable=True)
        except AllProvidersFailed as exc:
            log.warning("micro-payment check: providers unavailable: %s", exc)
            return MicroCheck("unavailable", "اتصال به بلاکچین موقتاً برقرار نیست؛ کمی بعد دوباره بررسی کنید")
        proof = find_proof(txs, address_raw=ch.address_raw, amount_nano=ch.amount_nano, not_before=ch.created_at)
        if proof is None:
            if ch.expires_at <= now:
                await self.store.fail_challenge(ch.id, "expired")
                return MicroCheck("expired", "مهلت این درخواست تمام شده است")
            return MicroCheck("pending", "تراکنش هنوز روی بلاکچین دیده نشده (یا هنوز نهایی نشده است)")
        if proof.utime > ch.expires_at + CLOCK_SKEW:
            await self.store.fail_challenge(ch.id, "paid after expiry")
            return MicroCheck("expired", "تراکنش پس از پایان مهلت ارسال شده است؛ یک درخواست جدید بسازید")
        out = next(o for o in proof.out_msgs if o.value_nano == ch.amount_nano and not o.is_external_in)
        comment_ok = normalize_comment(out.comment) == normalize_comment(ch.id)
        wallet = await self.store.consume_challenge_verify_wallet(
            ch.id, user_id, now, ch.address_raw, parse_address(ch.address_raw)[0].friendly(bounceable=False), None,
            method=PURPOSE)
        if wallet is None:
            return MicroCheck("used", "این درخواست قبلاً استفاده شده یا منقضی شده است")
        await self.store.audit(user_id, "wallet.verified", "wallet", str(wallet.id),
                          {"address": wallet.address_raw, "method": PURPOSE, "tx": proof.hash_hex,
                           "amount_nano": ch.amount_nano, "comment_matched": comment_ok, "provider": prov})
        return MicroCheck("verified", "کیف پول با پرداخت آزمایشی تأیید شد", wallet, proof.hash_hex)
