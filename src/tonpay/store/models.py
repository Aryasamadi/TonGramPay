"""Plain records shared by all store implementations. Times are UNIX epoch seconds (float)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class User:
    telegram_id: int
    username: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    display_name: str | None = None
    registered: bool = False
    status: str = "active"  # active | blocked | suspicious
    bot_blocked: bool = False
    created_at: float = 0.0
    updated_at: float = 0.0
    registered_at: float | None = None
    terms_accepted_at: float | None = None

    @property
    def tg_name(self) -> str:
        name = " ".join(x for x in (self.first_name, self.last_name) if x) or "—"
        return f"{name} (@{self.username})" if self.username else name


@dataclass
class Wallet:
    id: int
    user_id: int
    address_raw: str
    address_friendly: str
    label: str | None = None
    status: str = "unverified"  # unverified | verified | removed
    method: str = "manual"  # manual | sign_data | micro_payment
    public_key_hex: str | None = None
    is_default: bool = False
    created_at: float = 0.0
    verified_at: float | None = None


@dataclass
class Challenge:
    id: str
    user_id: int
    purpose: str
    payload_text: str
    network: str
    created_at: float
    expires_at: float
    used_at: float | None = None
    chat_id: int | None = None
    message_id: int | None = None
    result: str | None = None
    # micro_payment challenges only: the wallet that must send amount_nano (purpose "micro_payment").
    address_raw: str | None = None
    amount_nano: int | None = None


@dataclass
class PaymentLink:
    id: int
    code: str
    owner_user_id: int
    wallet_id: int
    recipient_address_raw: str
    title: str | None = None
    fixed_amount_nano: int | None = None
    status: str = "active"  # active | disabled | deleted
    created_at: float = 0.0


@dataclass
class Intent:
    id: str
    tracking_code: str
    comment: str
    recipient_user_id: int | None
    recipient_address_raw: str
    amount_nano: int
    status: str
    link_id: int | None = None
    parent_id: str | None = None
    payer_user_id: int | None = None
    asset: str = "TON"
    network: str = "-239"
    status_reason: str | None = None
    payer_identity: str = "pending"  # pending | telegram_attested | wallet_verified | unproven | anonymous
    payer_name_snapshot: str | None = None
    payer_username_snapshot: str | None = None
    recipient_name_snapshot: str | None = None
    sender_address_raw: str | None = None
    matched_tx_hash: str | None = None
    received_nano: int | None = None
    tx_valid_until: int | None = None
    attempt_no: int = 0
    widget_chat_id: int | None = None
    widget_message_id: int | None = None
    expires_at: float = 0.0
    created_at: float = 0.0
    updated_at: float = 0.0
    submitted_at: float | None = None
    confirmed_at: float | None = None
    chain_time: int | None = None
    provider: str | None = None
    version: int = 0


@dataclass
class SentReport:
    id: int
    intent_id: str
    user_id: int
    msg_hash: str
    wallet_address_raw: str
    query_id: str | None
    received_at: float
    status: str = "pending"  # pending | matched | failed | mismatch
    detail: str | None = None


@dataclass
class StoredTx:
    tx_hash: str
    account_raw: str
    lt: int
    utime: int
    source_raw: str | None
    value_nano: int | None
    comment: str | None
    provider: str
    intent_id: str | None
    match_status: str
    reason: str | None
    mc_block_seqno: int | None
    ext_msg_hash: str | None = None
    recorded_at: float = 0.0
    summary: dict[str, Any] = field(default_factory=dict)


@dataclass
class Job:
    id: int
    kind: str  # verify_report | match_tx
    ref: str
    status: str = "queued"  # queued | running | done | dead
    attempts: int = 0
    next_run_at: float = 0.0
    locked_until: float | None = None
    last_error: str | None = None
    created_at: float = 0.0


@dataclass
class Notification:
    id: int
    intent_id: str
    user_id: int
    kind: str  # payer_receipt | recipient_receipt | payer_notice | recipient_notice | admin_alert | widget_update
    status: str = "pending"  # pending | sent | failed_blocked | failed
    attempts: int = 0
    next_at: float = 0.0
    last_error: str | None = None
    sent_at: float | None = None


@dataclass
class PaymentEvent:
    intent_id: str
    from_status: str | None
    to_status: str
    reason: str | None
    actor: str
    at: float


@dataclass
class Cursor:
    account_raw: str
    last_lt: int = 0
    last_tx_hash: str | None = None
    min_utime: int = 0
    scanned_until: float = 0.0


@dataclass
class ApplyResult:
    changed: bool
    intent_id: str
    status: str
    child_id: str | None = None
    note: str = ""


@dataclass
class ProviderRow:
    id: int
    name: str
    kind: str  # toncenter_v3 | tonapi_v2
    base_url: str
    api_key_enc: bytes | None = None
    api_key_hint: str | None = None
    role: str = "fallback"  # primary | fallback
    priority: int = 100
    enabled: bool = True
    rps: float = 1.0
    last_success_at: float | None = None
    last_error_at: float | None = None
    last_error: str | None = None
    consecutive_failures: int = 0
    total_requests: int = 0
    total_errors: int = 0
    rate_limited: int = 0
    updated_at: float = 0.0
