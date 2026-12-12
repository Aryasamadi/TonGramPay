"""Store interface. PostgreSQL (``pg.PgStore``) is the production implementation; ``memory.MemoryStore``
mirrors its uniqueness/atomicity guarantees for fast unit tests. The same test-suite runs against both
(tests/test_engine.py uses TEST_DATABASE_URL in CI)."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from ..ton.models import ChainTx
from ..payments.verifier import Verdict
from .models import (ApplyResult, ProviderRow, Challenge, Cursor, Intent, Job, Notification, PaymentEvent, PaymentLink,
                     SentReport, StoredTx, User, Wallet)


class DuplicateError(Exception):
    """A uniqueness constraint was violated."""


class Store(ABC):
    # ---- updates / idempotency ------------------------------------------------
    @abstractmethod
    async def begin_update(self, update_id: int, kind: str, user_id: int | None) -> bool:
        """Register an incoming Telegram update. False if it was already processed successfully."""

    @abstractmethod
    async def finish_update(self, update_id: int, ok: bool, error: str | None = None) -> None: ...

    # ---- users ----------------------------------------------------------------
    @abstractmethod
    async def upsert_user(self, telegram_id: int, username: str | None, first_name: str | None,
                          last_name: str | None) -> User: ...

    @abstractmethod
    async def get_user(self, telegram_id: int) -> User | None: ...

    @abstractmethod
    async def register_user(self, telegram_id: int, display_name: str) -> User: ...

    @abstractmethod
    async def set_user_status(self, telegram_id: int, status: str) -> None: ...

    @abstractmethod
    async def set_bot_blocked(self, telegram_id: int, blocked: bool) -> None: ...

    @abstractmethod
    async def set_user_state(self, telegram_id: int, state: str | None, data: dict[str, Any] | None = None,
                             ttl: float = 900) -> None: ...

    @abstractmethod
    async def get_user_state(self, telegram_id: int) -> tuple[str | None, dict[str, Any]]: ...

    # ---- wallets ----------------------------------------------------------------
    @abstractmethod
    async def add_wallet(self, user_id: int, address_raw: str, address_friendly: str, *, label: str | None,
                         status: str, method: str, public_key_hex: str | None = None) -> Wallet: ...

    @abstractmethod
    async def list_wallets(self, user_id: int, include_removed: bool = False) -> list[Wallet]: ...

    @abstractmethod
    async def get_wallet(self, wallet_id: int) -> Wallet | None: ...

    @abstractmethod
    async def set_default_wallet(self, user_id: int, wallet_id: int) -> bool: ...

    @abstractmethod
    async def remove_wallet(self, user_id: int, wallet_id: int) -> bool: ...

    @abstractmethod
    async def add_wallet_observation(self, user_id: int, address_raw: str, source: str, intent_id: str,
                                     tx_hash: str | None) -> None: ...

    @abstractmethod
    async def list_wallet_observations(self, user_id: int) -> list[dict[str, Any]]: ...

    # ---- sign challenges --------------------------------------------------------
    @abstractmethod
    async def create_challenge(self, ch: Challenge) -> Challenge: ...

    @abstractmethod
    async def get_challenge(self, challenge_id: str) -> Challenge | None: ...

    @abstractmethod
    async def set_challenge_message(self, challenge_id: str, chat_id: int, message_id: int) -> None: ...

    @abstractmethod
    async def consume_challenge_verify_wallet(self, challenge_id: str, user_id: int, now: float,
                                              address_raw: str, address_friendly: str,
                                              public_key_hex: str | None, method: str = "sign_data") -> Wallet | None:
        """Atomically mark an unused, unexpired challenge used and store the verified wallet.
        Returns None if the challenge was already used/expired/belongs to someone else."""

    @abstractmethod
    async def create_micropay_challenge(self, ch: Challenge, now: float) -> tuple[Challenge, str]:
        """Create a micro-payment challenge for ``ch.address_raw`` unless one is already open.
        At most one open (unused, unexpired) micro-payment challenge may exist per address, across all users,
        so nobody can pile up challenges for someone else's address. Returns (challenge, status) where status
        is "created", "existing" (the same user's open challenge is returned) or "busy" (another user's)."""

    @abstractmethod
    async def fail_challenge(self, challenge_id: str, result: str) -> None: ...

    # ---- payment links ---------------------------------------------------------
    @abstractmethod
    async def create_link(self, link: PaymentLink) -> PaymentLink: ...

    @abstractmethod
    async def get_link_by_code(self, code: str) -> PaymentLink | None: ...

    @abstractmethod
    async def get_link(self, link_id: int) -> PaymentLink | None: ...

    @abstractmethod
    async def list_links(self, owner_user_id: int) -> list[PaymentLink]: ...

    @abstractmethod
    async def set_link_status(self, link_id: int, owner_user_id: int | None, status: str) -> bool: ...

    # ---- intents ---------------------------------------------------------------
    @abstractmethod
    async def create_intent(self, intent: Intent, actor: str) -> Intent: ...

    @abstractmethod
    async def get_intent(self, intent_id: str) -> Intent | None: ...

    @abstractmethod
    async def get_intent_by_tracking(self, tracking_code: str) -> Intent | None: ...

    @abstractmethod
    async def get_intent_by_comment(self, comment: str) -> Intent | None: ...

    @abstractmethod
    async def find_open_intent(self, payer_user_id: int, link_id: int) -> Intent | None: ...

    @abstractmethod
    async def count_open_intents(self, payer_user_id: int) -> int: ...

    @abstractmethod
    async def reserve_attempt(self, intent_id: str, expected_valid_until: int | None, new_valid_until: int,
                              now: float) -> Intent | None:
        """CAS: set a new tx_valid_until if the current value equals ``expected_valid_until``;
        moves CREATED -> AWAITING_PAYMENT. Returns the updated intent or None on conflict."""

    @abstractmethod
    async def set_widget_message(self, intent_id: str, chat_id: int, message_id: int) -> None: ...

    @abstractmethod
    async def transition(self, intent_id: str, to_status: str, reason: str | None, actor: str,
                         *, expected: set[str] | None = None, notify: list[tuple[str, int, str]] | None = None
                         ) -> Intent | None:
        """Validated status change (state machine). ``notify`` items are (kind, user_id, ...)."""

    @abstractmethod
    async def list_events(self, intent_id: str) -> list[PaymentEvent]: ...

    @abstractmethod
    async def list_expirable(self, now: float, limit: int = 100) -> list[Intent]: ...

    @abstractmethod
    async def list_scan_accounts(self) -> list[tuple[str, bool]]:
        """Distinct recipient accounts to monitor: (account_raw, has_open_intents)."""

    @abstractmethod
    async def list_user_payments(self, user_id: int, limit: int = 10) -> list[Intent]: ...

    @abstractmethod
    async def accept_terms(self, telegram_id: int, now: float) -> None: ...

    @abstractmethod
    async def count_link_paid(self, link_id: int) -> int:
        """Number of successful (confirmed/overpaid) payments made through a link."""

    @abstractmethod
    async def verified_wallet_owners(self, address_raw: str) -> list[int]:
        """Telegram IDs of users who verified control of ``address_raw`` (normally zero or one)."""

    @abstractmethod
    async def open_intents_for(self, payer_user_id: int, recipient_address_raw: str) -> list[Intent]:
        """Open (unpaid, unexpired-status) intents of a payer towards one recipient address."""

    # ---- sent reports ----------------------------------------------------------
    @abstractmethod
    async def record_sent_report(self, intent_id: str, user_id: int, msg_hash: str, wallet_raw: str,
                                 query_id: str | None, now: float) -> tuple[SentReport, bool]: ...

    @abstractmethod
    async def get_sent_report(self, report_id: int) -> SentReport | None: ...

    @abstractmethod
    async def list_sent_reports(self, intent_id: str) -> list[SentReport]: ...

    @abstractmethod
    async def set_report_status(self, report_id: int, status: str, detail: str | None) -> None: ...

    # ---- chain evidence --------------------------------------------------------
    @abstractmethod
    async def get_tx(self, tx_hash: str) -> StoredTx | None: ...

    @abstractmethod
    async def apply_verdict(self, intent_id: str, tx: ChainTx | None, verdict: Verdict, *, attested: bool,
                            allow_comment_only: bool, actor: str, admin_ids: frozenset[int],
                            report_id: int | None = None, ext_msg_hash: str | None = None,
                            now: float, wallet_verified: bool = False) -> ApplyResult:
        """Atomically record evidence and apply the decision (see payments.decisions.decide).

        ``wallet_verified``: the sender is a wallet the payer verified in the bot (identity 'wallet_verified')."""

    @abstractmethod
    async def record_unsolicited(self, tx: ChainTx, recipient_user_id: int | None, reason: str,
                                 admin_ids: frozenset[int], alert: bool, now: float) -> ApplyResult | None:
        """Record an incoming transfer that matches no order as an ANONYMOUS payment (idempotent)."""

    @abstractmethod
    async def get_cursor(self, account_raw: str) -> Cursor | None: ...

    @abstractmethod
    async def save_cursor(self, cursor: Cursor) -> None: ...

    @abstractmethod
    async def recipient_user_for_account(self, account_raw: str) -> int | None: ...

    # ---- jobs --------------------------------------------------------------------
    @abstractmethod
    async def enqueue_job(self, kind: str, ref: str, run_at: float, created_at: float | None = None) -> Job: ...

    @abstractmethod
    async def has_open_job(self, kind: str, ref_prefix: str) -> bool:
        """True if a queued or running job of ``kind`` has a ref starting with ``ref_prefix``."""

    @abstractmethod
    async def claim_jobs(self, now: float, limit: int, lease: float) -> list[Job]: ...

    @abstractmethod
    async def finish_job(self, job_id: int, done: bool, error: str | None, next_run_at: float | None,
                         dead: bool = False) -> None: ...

    # ---- notifications -------------------------------------------------------
    @abstractmethod
    async def add_notifications(self, intent_id: str, items: list[tuple[str, int]]) -> None: ...

    @abstractmethod
    async def due_notifications(self, now: float, limit: int) -> list[Notification]: ...

    @abstractmethod
    async def mark_notification(self, notif_id: int, status: str, error: str | None, next_at: float | None) -> None: ...

    # ---- audit / settings ------------------------------------------------------
    @abstractmethod
    async def audit(self, actor: int | None, action: str, target_type: str, target_id: str | None,
                    details: dict[str, Any] | None = None) -> None: ...

    @abstractmethod
    async def get_setting(self, key: str) -> Any: ...

    @abstractmethod
    async def set_setting(self, key: str, value: Any, actor: int | None = None) -> None: ...

    @abstractmethod
    async def log_reconciliation(self, intent_id: str | None, provider: str | None, action: str, result: str,
                                 details: dict[str, Any] | None = None) -> None: ...

    # ---- admin / operations (implemented by PgStore; MemoryStore has simple versions) ----
    async def admin_search_users(self, query: str, limit: int = 10) -> list[User]:
        raise NotImplementedError

    async def admin_list_users(self, status: str, offset: int, limit: int) -> list[User]:
        raise NotImplementedError

    async def admin_find_payments(self, field: str, value: str, limit: int = 10) -> list[Intent]:
        raise NotImplementedError

    async def admin_list_payments(self, status: str | None, offset: int, limit: int) -> tuple[list[Intent], int]:
        raise NotImplementedError

    async def admin_counts(self) -> dict[str, Any]:
        raise NotImplementedError

    async def admin_list_jobs(self, limit: int = 15) -> list[Job]:
        raise NotImplementedError

    async def admin_failed_notifications(self, limit: int = 15) -> list[Notification]:
        raise NotImplementedError

    async def admin_recon_logs(self, intent_id: str, limit: int = 8) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def list_audit(self, limit: int = 20) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def add_system_event(self, level: str, source: str, message: str) -> None:
        raise NotImplementedError

    async def list_system_events(self, limit: int = 20) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def export_payments(self, since: float) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def ping(self) -> float:
        raise NotImplementedError

    async def list_providers(self) -> list[ProviderRow]:
        raise NotImplementedError

    async def get_provider(self, provider_id: int) -> ProviderRow | None:
        raise NotImplementedError

    async def add_provider(self, row: ProviderRow) -> ProviderRow:
        raise NotImplementedError

    async def update_provider(self, provider_id: int, **fields: Any) -> None:
        raise NotImplementedError

    async def delete_provider(self, provider_id: int) -> None:
        raise NotImplementedError

    async def provider_health(self, provider_id: int, ok: bool, error: str | None, rate_limited: bool) -> None:
        raise NotImplementedError
