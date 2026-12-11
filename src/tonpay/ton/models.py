"""Provider-independent blockchain data model used by the verifier."""
from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, field


def hash_to_hex(value: str | None) -> str | None:
    """Accept hex, base64 or base64url 32-byte hashes; return lowercase hex or None."""
    if not value:
        return None
    s = value.strip()
    if len(s) == 64:
        try:
            bytes.fromhex(s)
            return s.lower()
        except ValueError:
            pass
    try:
        pad = "=" * (-len(s) % 4)
        raw = base64.urlsafe_b64decode(s + pad) if ("-" in s or "_" in s) else base64.b64decode(s + pad, validate=True)
    except (binascii.Error, ValueError):
        return None
    return raw.hex() if len(raw) == 32 else None


@dataclass(frozen=True)
class FinalityPolicy:
    """How strictly a transaction must be committed before it can credit an order.

    ``margin``: the indexer must already have indexed at least this many masterchain blocks after the one
    that includes the transaction. ``finalized_int``: if set, Toncenter's numeric ``finality`` field must
    equal this value (its meaning is undocumented, so it is only enforced once calibrated on live data).
    """

    margin: int = 1
    finalized_int: int | None = None


_policy = FinalityPolicy()


def configure_finality(margin: int, finalized_int: int | None) -> None:
    global _policy
    if margin < 1:
        raise ValueError("finality margin must be >= 1")
    _policy = FinalityPolicy(margin, finalized_int)


def finality_policy() -> FinalityPolicy:
    return _policy


@dataclass(frozen=True)
class ChainMsg:
    hash_hex: str | None
    hash_norm_hex: str | None
    source_raw: str | None
    destination_raw: str | None
    value_nano: int | None
    bounce: bool | None
    bounced: bool | None
    comment: str | None
    opcode: int | None
    is_external_in: bool


@dataclass(frozen=True)
class ChainTx:
    provider: str
    hash_hex: str
    account_raw: str
    lt: int
    utime: int
    mc_block_seqno: int | None
    emulated: bool
    finality: str | None
    aborted: bool | None
    compute_success: bool | None
    compute_skipped: bool | None
    action_success: bool | None
    has_bounce_phase: bool
    credit_nano: int | None
    in_msg: ChainMsg | None
    out_msgs: tuple[ChainMsg, ...] = field(default_factory=tuple)
    # Raw numeric ``finality`` from Toncenter v3 (undocumented meaning; enforced only via FinalityPolicy).
    finality_int: int | None = None
    # Last masterchain seqno the *same* indexer had committed when this record was read (None = unknown).
    indexer_head_seqno: int | None = None

    def is_final(self) -> bool:
        """Fail-closed finality check (docs.ton.org: a transaction is irreversible once its shard block is
        committed to a masterchain block; "confirmed" can still roll back, only "finalized" cannot).

        Final only if: not an emulation; any string finality equals "finalized"; the numeric finality matches
        the calibrated value when one is configured; the transaction references a masterchain block; and the
        indexer has committed at least ``margin`` further masterchain blocks. Unknown data means not final.
        """
        if self.emulated:
            return False
        if isinstance(self.finality, str) and self.finality and self.finality != "finalized":
            return False
        p = _policy
        if p.finalized_int is not None and self.finality_int != p.finalized_int:
            return False
        seq, head = self.mc_block_seqno, self.indexer_head_seqno
        if not isinstance(seq, int) or seq <= 0 or not isinstance(head, int):
            return False
        return head - seq >= p.margin

    def summary(self) -> dict[str, object]:
        im = self.in_msg
        return {
            "provider": self.provider, "hash": self.hash_hex, "account": self.account_raw, "lt": self.lt,
            "utime": self.utime, "mc_block_seqno": self.mc_block_seqno, "indexer_head_seqno": self.indexer_head_seqno,
            "finality": self.finality, "finality_int": self.finality_int, "is_final": self.is_final(),
            "emulated": self.emulated,
            "aborted": self.aborted, "compute_success": self.compute_success,
            "compute_skipped": self.compute_skipped, "action_success": self.action_success,
            "bounce_phase": self.has_bounce_phase, "credit": self.credit_nano,
            "in_source": im.source_raw if im else None, "in_value": im.value_nano if im else None,
            "in_comment": im.comment if im else None, "in_bounced": im.bounced if im else None,
            "out_count": len(self.out_msgs),
        }


@dataclass(frozen=True)
class AccountState:
    status: str  # active | uninit | frozen | nonexist
    code_boc: str | None
    code_hash_hex: str | None
