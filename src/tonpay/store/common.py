"""Store-independent planning for ``apply_verdict`` so Memory and PostgreSQL behave identically."""
from __future__ import annotations

from dataclasses import dataclass

from ..payments.decisions import ADMIN, PAYER, RECIPIENT, Decision, decide
from ..payments.states import PaymentStatus as S
from ..payments.verifier import Outcome, Verdict
from ..ton.models import ChainTx
from .models import Intent, StoredTx


@dataclass
class Plan:
    action: str  # conflict | noop | upgrade | apply | child
    decision: Decision | None
    note: str
    upgrade_to: str | None = None


def audience(items: list[tuple[str, str]], intent: Intent, admin_ids: frozenset[int]) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    for who, kind in items:
        if who == PAYER and intent.payer_user_id is not None:
            out.append((kind, intent.payer_user_id))
        elif who == RECIPIENT and intent.recipient_user_id is not None:
            out.append((kind, intent.recipient_user_id))
        elif who == ADMIN:
            out.extend((kind, a) for a in sorted(admin_ids))
    seen: set[tuple[str, int]] = set()
    return [x for x in out if not (x in seen or seen.add(x))]


def plan_apply(intent: Intent, existing: StoredTx | None, tx: ChainTx | None, verdict: Verdict, *,
               attested: bool, allow_comment_only: bool, wallet_verified: bool = False) -> Plan:
    if tx is not None and existing is not None:
        if existing.intent_id is not None and existing.intent_id != intent.id:
            return Plan("conflict", None, f"tx already attributed to payment {existing.intent_id}")
        if existing.intent_id == intent.id:
            # Same evidence seen again (redelivery, scanner + verifier). Allow only an identity upgrade.
            if (attested and intent.payer_identity != "telegram_attested"
                    and intent.matched_tx_hash == tx.hash_hex and verdict.is_payment):
                target = None
                if intent.status == S.MANUAL_REVIEW.value and (intent.status_reason or "").startswith("comment_only"):
                    target = {Outcome.CONFIRMED: S.CONFIRMED, Outcome.UNDERPAID: S.UNDERPAID,
                              Outcome.OVERPAID: S.OVERPAID}[verdict.outcome].value
                return Plan("upgrade", None, "identity upgraded to telegram_attested", upgrade_to=target)
            return Plan("noop", None, "evidence already recorded")
    d = decide(intent.status, intent.matched_tx_hash is not None, verdict, attested=attested,
               allow_comment_only=allow_comment_only, tx_present=tx is not None, wallet_verified=wallet_verified)
    if d.child_duplicate:
        return Plan("child", d, d.reason)
    return Plan("apply", d, d.reason)
