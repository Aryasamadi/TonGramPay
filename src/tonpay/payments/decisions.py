"""Pure decision function: how a verdict changes a payment record."""
from __future__ import annotations

from dataclasses import dataclass, field

from .states import PAID, PaymentStatus as S, can_transition
from .verifier import Outcome, Verdict

ADMIN = "admins"
PAYER = "payer"
RECIPIENT = "recipient"


@dataclass
class Decision:
    new_status: S | None
    reason: str
    bind_tx: bool = False
    child_duplicate: bool = False
    identity: str | None = None
    match_status: str = "matched"
    notify: list[tuple[str, str]] = field(default_factory=list)  # (audience, kind)


def _paid_notifications() -> list[tuple[str, str]]:
    return [(PAYER, "payer_receipt"), (RECIPIENT, "recipient_receipt"), (PAYER, "widget_update")]


def _notice() -> list[tuple[str, str]]:
    return [(PAYER, "payer_notice"), (RECIPIENT, "recipient_notice"), (PAYER, "widget_update")]


def decide(current_status: str, has_matched_tx: bool, verdict: Verdict, *, attested: bool,
           allow_comment_only: bool, tx_present: bool, wallet_verified: bool = False) -> Decision:
    cur = S(current_status)
    o = verdict.outcome
    if verdict.retry:
        if cur == S.SUBMITTED:
            return Decision(S.PENDING_VERIFICATION, verdict.reason, notify=[])
        return Decision(None, verdict.reason)

    # A second on-chain transfer for an order that already has one: never re-credit it.
    if has_matched_tx and tx_present and o in (Outcome.CONFIRMED, Outcome.UNDERPAID, Outcome.OVERPAID):
        return Decision(None, "additional transfer for an order that already has a matched transaction",
                        child_duplicate=True, match_status="duplicate",
                        notify=[(PAYER, "payer_notice"), (RECIPIENT, "recipient_notice"), (ADMIN, "admin_alert")])
    if has_matched_tx:
        return Decision(None, f"ignored {o.value}: order already has a matched transaction",
                        match_status="ignored")

    target: S
    identity: str | None = None
    bind = False
    notify: list[tuple[str, str]]
    match = "matched"
    reason = verdict.reason
    if o in (Outcome.CONFIRMED, Outcome.UNDERPAID, Outcome.OVERPAID):
        mapped = {Outcome.CONFIRMED: S.CONFIRMED, Outcome.UNDERPAID: S.UNDERPAID, Outcome.OVERPAID: S.OVERPAID}[o]
        bind = True
        if attested:
            target, identity = mapped, "telegram_attested"
        elif wallet_verified:
            # Sent from a wallet this payer proved control of in the bot (sign_data or micro_payment).
            target, identity = mapped, "wallet_verified"
        elif allow_comment_only:
            target, identity = mapped, "unproven"
        else:
            target, identity = S.MANUAL_REVIEW, "unproven"
            reason = f"comment_only: matched by unique tracking code only ({o.value}); payer not attested"
        if target in PAID:
            notify = _paid_notifications()
            if target == S.OVERPAID:
                # The bot holds no keys and cannot refund: an admin must arrange the excess return off-bot.
                notify = notify + [(ADMIN, "admin_alert")]
        elif target == S.MANUAL_REVIEW:
            notify = [(ADMIN, "admin_alert"), (PAYER, "widget_update")]
        else:
            notify = _notice()
    elif o == Outcome.BOUNCED:
        target, bind, match, notify = S.BOUNCED, tx_present, "bounced", _notice()
    elif o == Outcome.FAILED:
        target, match, notify = S.FAILED, "failed", _notice()
    elif o in (Outcome.WRONG_SENDER, Outcome.COMMENT_MISMATCH, Outcome.WRONG_DESTINATION, Outcome.NEEDS_REVIEW,
               Outcome.NOT_INCOMING):
        target, match = S.MANUAL_REVIEW, "mismatch"
        notify = [(ADMIN, "admin_alert")]
    else:  # pragma: no cover - all outcomes handled above
        return Decision(None, f"unhandled outcome {o.value}")

    if bind and not tx_present:
        return Decision(None, "payment outcome without a recipient transaction is not allowed")
    if cur == target:
        return Decision(None, "no change", bind_tx=False, identity=identity, match_status=match)
    if not can_transition(cur, target):
        if target != S.MANUAL_REVIEW and can_transition(cur, S.MANUAL_REVIEW):
            return Decision(S.MANUAL_REVIEW, f"{reason} (from {cur.value}; needs review)", bind_tx=bind,
                            identity=identity, match_status=match, notify=[(ADMIN, "admin_alert")])
        return Decision(None, f"transition {cur.value}->{target.value} not allowed; evidence recorded",
                        match_status=match)
    return Decision(target, reason, bind_tx=bind, identity=identity, match_status=match, notify=notify)
