"""Payment state machine. Every status change goes through ``assert_transition``."""
from __future__ import annotations

from enum import StrEnum


class PaymentStatus(StrEnum):
    CREATED = "created"
    AWAITING_PAYMENT = "awaiting_payment"
    SUBMITTED = "submitted"
    PENDING_VERIFICATION = "pending_verification"
    CONFIRMED = "confirmed"
    UNDERPAID = "underpaid"
    OVERPAID = "overpaid"
    DUPLICATE = "duplicate"
    FAILED = "failed"
    BOUNCED = "bounced"
    EXPIRED = "expired"
    ANONYMOUS = "anonymous"
    MANUAL_REVIEW = "manual_review"


S = PaymentStatus

# Statuses that require a matched, verified on-chain transaction (also enforced by a DB CHECK).
REQUIRES_TX = frozenset({S.CONFIRMED, S.UNDERPAID, S.OVERPAID, S.DUPLICATE, S.ANONYMOUS, S.BOUNCED})
# Statuses for which a successful-payment receipt is issued.
PAID = frozenset({S.CONFIRMED, S.OVERPAID})
OPEN = frozenset({S.CREATED, S.AWAITING_PAYMENT, S.SUBMITTED, S.PENDING_VERIFICATION})
TERMINAL = frozenset({S.CONFIRMED, S.OVERPAID, S.DUPLICATE})

TRANSITIONS: dict[PaymentStatus, frozenset[PaymentStatus]] = {
    # CREATED can be paid directly through an external wallet link (no widget attempt reserved).
    S.CREATED: frozenset({S.AWAITING_PAYMENT, S.SUBMITTED, S.PENDING_VERIFICATION, S.EXPIRED, S.FAILED,
                          S.MANUAL_REVIEW, S.CONFIRMED, S.UNDERPAID, S.OVERPAID, S.BOUNCED}),
    S.AWAITING_PAYMENT: frozenset({S.SUBMITTED, S.PENDING_VERIFICATION, S.EXPIRED, S.MANUAL_REVIEW, S.FAILED,
                                   S.CONFIRMED, S.UNDERPAID, S.OVERPAID, S.BOUNCED}),
    S.SUBMITTED: frozenset({S.PENDING_VERIFICATION, S.CONFIRMED, S.UNDERPAID, S.OVERPAID, S.FAILED, S.BOUNCED,
                            S.MANUAL_REVIEW, S.EXPIRED}),
    S.PENDING_VERIFICATION: frozenset({S.CONFIRMED, S.UNDERPAID, S.OVERPAID, S.FAILED, S.BOUNCED,
                                       S.MANUAL_REVIEW, S.EXPIRED}),
    S.EXPIRED: frozenset({S.PENDING_VERIFICATION, S.MANUAL_REVIEW, S.CONFIRMED, S.UNDERPAID, S.OVERPAID,
                          S.BOUNCED}),
    S.FAILED: frozenset({S.MANUAL_REVIEW, S.PENDING_VERIFICATION}),
    S.BOUNCED: frozenset({S.MANUAL_REVIEW}),
    S.UNDERPAID: frozenset({S.MANUAL_REVIEW}),
    S.MANUAL_REVIEW: frozenset({S.CONFIRMED, S.UNDERPAID, S.OVERPAID, S.FAILED, S.BOUNCED, S.EXPIRED,
                                S.PENDING_VERIFICATION}),
    S.ANONYMOUS: frozenset({S.MANUAL_REVIEW}),
    S.CONFIRMED: frozenset(),
    S.OVERPAID: frozenset(),
    S.DUPLICATE: frozenset(),
}


class TransitionError(Exception):
    pass


def can_transition(src: PaymentStatus | str, dst: PaymentStatus | str) -> bool:
    return PaymentStatus(dst) in TRANSITIONS[PaymentStatus(src)]


def assert_transition(src: PaymentStatus | str, dst: PaymentStatus | str) -> None:
    if not can_transition(src, dst):
        raise TransitionError(f"illegal payment transition {src} -> {dst}")


LABELS_FA = {
    S.CREATED: "ایجادشده", S.AWAITING_PAYMENT: "در انتظار پرداخت", S.SUBMITTED: "ارسال‌شده از کیف پول",
    S.PENDING_VERIFICATION: "در حال تأیید روی بلاکچین", S.CONFIRMED: "تأییدشده", S.UNDERPAID: "پرداخت ناقص",
    S.OVERPAID: "پرداخت بیش از مبلغ", S.DUPLICATE: "پرداخت تکراری", S.FAILED: "ناموفق",
    S.BOUNCED: "برگشت‌خورده (Bounce)", S.EXPIRED: "منقضی‌شده", S.ANONYMOUS: "پرداخت‌کننده ناشناس",
    S.MANUAL_REVIEW: "نیازمند بررسی دستی",
}


def label(status: str) -> str:
    try:
        return LABELS_FA[PaymentStatus(status)]
    except ValueError:
        return status
