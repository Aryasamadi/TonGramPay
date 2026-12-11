"""Pure verification rules for on-chain evidence. No I/O here: fully unit-testable.

Widget flow (Telegram-attested):
  1. sender wallet tx whose external-in message has the normalized hash ``msg_hash``
  2. its single outgoing internal message to the recipient
  3. the recipient's tx that received exactly that message (credit side)
Only (3) credits an order; (1) and (2) bind it to the wallet Telegram reported.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from ..ton.address import same_address
from ..ton.comment import normalize_comment
from ..ton.models import ChainMsg, ChainTx


class Outcome(StrEnum):
    CONFIRMED = "confirmed"
    UNDERPAID = "underpaid"
    OVERPAID = "overpaid"
    BOUNCED = "bounced"
    FAILED = "failed"
    NOT_FINAL = "not_final"
    NOT_FOUND = "not_found"
    WRONG_DESTINATION = "wrong_destination"
    WRONG_SENDER = "wrong_sender"
    COMMENT_MISMATCH = "comment_mismatch"
    NOT_INCOMING = "not_incoming"
    INSUFFICIENT_DATA = "insufficient_data"
    NEEDS_REVIEW = "needs_review"


PAYMENT_OUTCOMES = frozenset({Outcome.CONFIRMED, Outcome.UNDERPAID, Outcome.OVERPAID})
RETRY_OUTCOMES = frozenset({Outcome.NOT_FINAL, Outcome.NOT_FOUND, Outcome.INSUFFICIENT_DATA})


@dataclass(frozen=True)
class Expected:
    recipient_raw: str
    amount_nano: int
    comment: str | None
    sender_raw: str | None = None


@dataclass(frozen=True)
class Verdict:
    outcome: Outcome
    reason: str
    received_nano: int | None = None
    sender_raw: str | None = None

    @property
    def is_payment(self) -> bool:
        return self.outcome in PAYMENT_OUTCOMES

    @property
    def retry(self) -> bool:
        return self.outcome in RETRY_OUTCOMES


def evaluate_incoming(tx: ChainTx, exp: Expected) -> Verdict:
    """Decide whether ``tx`` (on the recipient account) pays the expected order."""
    if not tx.is_final():
        return Verdict(Outcome.NOT_FINAL, "transaction not yet committed to a masterchain block")
    if not same_address(tx.account_raw, exp.recipient_raw):
        return Verdict(Outcome.WRONG_DESTINATION, "transaction belongs to another account")
    m = tx.in_msg
    if m is None:
        return Verdict(Outcome.INSUFFICIENT_DATA, "incoming message missing in provider data")
    if m.is_external_in or m.source_raw is None:
        return Verdict(Outcome.NOT_INCOMING, "not an incoming internal transfer")
    if m.bounced:
        return Verdict(Outcome.NOT_INCOMING, "message is a bounce, not a payment")
    if not same_address(m.destination_raw, exp.recipient_raw):
        return Verdict(Outcome.WRONG_DESTINATION, "message destination differs from the recipient")
    if exp.sender_raw is not None and not same_address(m.source_raw, exp.sender_raw):
        return Verdict(Outcome.WRONG_SENDER, "sender differs from the wallet that submitted the payment",
                       sender_raw=m.source_raw)
    if exp.comment is not None and normalize_comment(m.comment) != normalize_comment(exp.comment):
        return Verdict(Outcome.COMMENT_MISMATCH, "comment does not match the tracking code", sender_raw=m.source_raw)
    if m.value_nano is None:
        return Verdict(Outcome.INSUFFICIENT_DATA, "message value missing", sender_raw=m.source_raw)
    bounced_back = any(o.bounced for o in tx.out_msgs) or tx.has_bounce_phase
    if bounced_back:
        return Verdict(Outcome.BOUNCED, "recipient bounced the transfer back to the sender",
                       received_nano=0, sender_raw=m.source_raw)
    if tx.aborted is None or tx.compute_skipped is None and tx.compute_success is None:
        return Verdict(Outcome.INSUFFICIENT_DATA, "execution phases missing in provider data", sender_raw=m.source_raw)
    if tx.aborted or tx.compute_skipped or tx.compute_success is False or tx.action_success is False:
        return Verdict(Outcome.NEEDS_REVIEW,
                       "transfer arrived but recipient execution did not complete normally "
                       "(aborted/skipped compute) without a bounce", received_nano=m.value_nano,
                       sender_raw=m.source_raw)
    if tx.credit_nano is None:
        return Verdict(Outcome.INSUFFICIENT_DATA, "credit phase missing", sender_raw=m.source_raw)
    got = m.value_nano
    if got < exp.amount_nano:
        return Verdict(Outcome.UNDERPAID, f"received {got} < expected {exp.amount_nano}", got, m.source_raw)
    if got > exp.amount_nano:
        return Verdict(Outcome.OVERPAID, f"received {got} > expected {exp.amount_nano}", got, m.source_raw)
    return Verdict(Outcome.CONFIRMED, "amount, recipient, sender, comment and finality verified", got, m.source_raw)


@dataclass(frozen=True)
class SenderCheck:
    ok: bool
    outcome: Outcome
    reason: str
    out_msg: ChainMsg | None = None


def evaluate_sender(tx: ChainTx, *, wallet_raw: str, msg_hash_hex: str, recipient_raw: str) -> SenderCheck:
    """Validate the sender-side transaction found by the widget's ``msg_hash``."""
    if not tx.is_final():
        return SenderCheck(False, Outcome.NOT_FINAL, "sender transaction not final")
    if not same_address(tx.account_raw, wallet_raw):
        return SenderCheck(False, Outcome.WRONG_SENDER, "msg_hash resolved to a different wallet than Telegram reported")
    m = tx.in_msg
    if m is None or not m.is_external_in:
        return SenderCheck(False, Outcome.INSUFFICIENT_DATA, "sender transaction has no external-in message")
    h = msg_hash_hex.lower()
    if h not in {m.hash_hex, m.hash_norm_hex}:
        return SenderCheck(False, Outcome.INSUFFICIENT_DATA, "external message hash does not match msg_hash")
    if tx.aborted or tx.compute_success is False or tx.action_success is False:
        return SenderCheck(False, Outcome.FAILED, "sender wallet transaction failed; no funds were sent")
    if tx.compute_success is None or tx.aborted is None:
        return SenderCheck(False, Outcome.INSUFFICIENT_DATA, "sender execution phases missing")
    to_recipient = [o for o in tx.out_msgs if same_address(o.destination_raw, recipient_raw)]
    if not to_recipient:
        others = [o for o in tx.out_msgs if not o.is_external_in]
        reason = "sender transaction sent no transfer to the recipient" + (
            " (sent to another address)" if others else "")
        return SenderCheck(False, Outcome.WRONG_DESTINATION if others else Outcome.FAILED, reason)
    if len(to_recipient) > 1:
        return SenderCheck(False, Outcome.NEEDS_REVIEW, "multiple transfers to the recipient in one transaction")
    out = to_recipient[0]
    if not out.hash_hex:
        return SenderCheck(False, Outcome.INSUFFICIENT_DATA, "outgoing message hash missing")
    return SenderCheck(True, Outcome.CONFIRMED, "sender transaction ok", out)


def consistent(a: ChainTx, b: ChainTx) -> bool:
    """Cross-provider consistency check for quorum confirmation."""
    if a.hash_hex != b.hash_hex or not same_address(a.account_raw, b.account_raw) or a.lt != b.lt:
        return False
    ma, mb = a.in_msg, b.in_msg
    if ma is None or mb is None:
        return False
    return (same_address(ma.source_raw, mb.source_raw) and ma.value_nano == mb.value_nano
            and normalize_comment(ma.comment) == normalize_comment(mb.comment)
            and bool(ma.bounced) == bool(mb.bounced))
