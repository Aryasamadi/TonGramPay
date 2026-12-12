"""PostgreSQL store (asyncpg). All financial state changes run inside transactions with row locks;
uniqueness (tracking code, comment, tx_hash, msg_hash, update_id, active job) is enforced by the schema."""
from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from ..payments.states import PaymentStatus as S, assert_transition
from ..payments.verifier import Verdict
from ..ton.models import ChainTx
from .base import DuplicateError, Store
from .common import audience, plan_apply
from .models import (ApplyResult, Challenge, Cursor, Intent, Job, Notification, PaymentEvent, PaymentLink,
                     ProviderRow, SentReport, StoredTx, User, Wallet)

try:  # imported lazily so unit tests without asyncpg can import this package
    import asyncpg
except ImportError:  # pragma: no cover
    asyncpg = None  # type: ignore[assignment]

OPEN_SQL = "('created','awaiting_payment','submitted','pending_verification')"


def dt(x: float | None) -> datetime | None:
    return None if x is None else datetime.fromtimestamp(float(x), tz=UTC)


def ep(d: datetime | None) -> float | None:
    return None if d is None else d.timestamp()


def num(x: Any) -> int | None:
    return None if x is None else int(x)


def D(x: int | None) -> Decimal | None:
    return None if x is None else Decimal(int(x))


def U(x: str | None) -> uuid.UUID | None:
    return None if x is None else uuid.UUID(str(x))


def _user(r: Any) -> User:
    return User(r["telegram_id"], r["username"], r["first_name"], r["last_name"], r["display_name"], r["registered"],
                r["status"], r["bot_blocked"], ep(r["created_at"]) or 0, ep(r["updated_at"]) or 0, ep(r["registered_at"]),
                ep(r["terms_accepted_at"]))


def _wallet(r: Any) -> Wallet:
    return Wallet(r["id"], r["user_id"], r["address_raw"], r["address_friendly"], r["label"], r["status"], r["method"],
                  r["public_key_hex"], r["is_default"], ep(r["created_at"]) or 0, ep(r["verified_at"]))


def _link(r: Any) -> PaymentLink:
    return PaymentLink(r["id"], r["code"], r["owner_user_id"], r["wallet_id"], r["recipient_address_raw"], r["title"],
                       num(r["fixed_amount_nano"]), r["status"], ep(r["created_at"]) or 0)


def _intent(r: Any) -> Intent:
    return Intent(
        id=str(r["id"]), tracking_code=r["tracking_code"], comment=r["comment"], recipient_user_id=r["recipient_user_id"],
        recipient_address_raw=r["recipient_address_raw"], amount_nano=int(r["amount_nano"]), status=r["status"],
        link_id=r["link_id"], parent_id=str(r["parent_id"]) if r["parent_id"] else None, payer_user_id=r["payer_user_id"],
        asset=r["asset"], network=r["network"], status_reason=r["status_reason"], payer_identity=r["payer_identity"],
        payer_name_snapshot=r["payer_name_snapshot"], payer_username_snapshot=r["payer_username_snapshot"],
        recipient_name_snapshot=r["recipient_name_snapshot"], sender_address_raw=r["sender_address_raw"],
        matched_tx_hash=r["matched_tx_hash"], received_nano=num(r["received_nano"]), tx_valid_until=r["tx_valid_until"],
        attempt_no=r["attempt_no"], widget_chat_id=r["widget_chat_id"], widget_message_id=r["widget_message_id"],
        expires_at=ep(r["expires_at"]) or 0, created_at=ep(r["created_at"]) or 0, updated_at=ep(r["updated_at"]) or 0,
        submitted_at=ep(r["submitted_at"]), confirmed_at=ep(r["confirmed_at"]), chain_time=r["chain_time"],
        provider=r["provider"], version=r["version"])


def _report(r: Any) -> SentReport:
    return SentReport(r["id"], str(r["intent_id"]), r["user_id"], r["msg_hash"], r["wallet_address_raw"], r["query_id"],
                      ep(r["received_at"]) or 0, r["status"], r["detail"])


def _job(r: Any) -> Job:
    return Job(r["id"], r["kind"], r["ref"], r["status"], r["attempts"], ep(r["next_run_at"]) or 0,
               ep(r["locked_until"]), r["last_error"], ep(r["created_at"]) or 0)


def _notif(r: Any) -> Notification:
    return Notification(r["id"], str(r["intent_id"]), r["user_id"], r["kind"], r["status"], r["attempts"],
                        ep(r["next_at"]) or 0, r["last_error"], ep(r["sent_at"]))


def _provider(r: Any) -> ProviderRow:
    return ProviderRow(r["id"], r["name"], r["kind"], r["base_url"], bytes(r["api_key_enc"]) if r["api_key_enc"] else None,
                       r["api_key_hint"], r["role"], r["priority"], r["enabled"], r["rps"], ep(r["last_success_at"]),
                       ep(r["last_error_at"]), r["last_error"], r["consecutive_failures"], r["total_requests"],
                       r["total_errors"], r["rate_limited"], ep(r["updated_at"]) or 0)


async def _init_conn(conn: Any) -> None:
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


class PgStore(Store):
    def __init__(self, pool: Any) -> None:
        self.pool = pool

    @classmethod
    async def connect(cls, dsn: str, *, min_size: int = 1, max_size: int = 10) -> "PgStore":
        if asyncpg is None:
            raise RuntimeError("asyncpg is not installed")
        pool = await asyncpg.create_pool(dsn, min_size=min_size, max_size=max_size, init=_init_conn,
                                         command_timeout=30)
        return cls(pool)

    async def close(self) -> None:
        await self.pool.close()

    # ---- updates
    async def begin_update(self, update_id: int, kind: str, user_id: int | None) -> bool:
        r = await self.pool.fetchrow(
            """INSERT INTO webhook_events(update_id, kind, user_id, status) VALUES ($1,$2,$3,'processing')
               ON CONFLICT (update_id) DO UPDATE SET attempts = webhook_events.attempts + 1,
                 status = CASE WHEN webhook_events.status = 'done' THEN 'done' ELSE 'processing' END
               RETURNING status, (xmax = 0) AS inserted""", update_id, kind[:40], user_id)
        return bool(r["inserted"]) or r["status"] != "done"

    async def finish_update(self, update_id: int, ok: bool, error: str | None = None) -> None:
        await self.pool.execute("UPDATE webhook_events SET status=$2, error=$3, processed_at=now() WHERE update_id=$1",
                                update_id, "done" if ok else "failed", error)

    # ---- users
    async def upsert_user(self, telegram_id: int, username: str | None, first_name: str | None,
                          last_name: str | None) -> User:
        r = await self.pool.fetchrow(
            """INSERT INTO users(telegram_id, username, first_name, last_name) VALUES ($1,$2,$3,$4)
               ON CONFLICT (telegram_id) DO UPDATE SET username=EXCLUDED.username, first_name=EXCLUDED.first_name,
                 last_name=EXCLUDED.last_name, updated_at=now() RETURNING *""",
            telegram_id, username, first_name, last_name)
        return _user(r)

    async def get_user(self, telegram_id: int) -> User | None:
        r = await self.pool.fetchrow("SELECT * FROM users WHERE telegram_id=$1", telegram_id)
        return _user(r) if r else None

    async def register_user(self, telegram_id: int, display_name: str) -> User:
        r = await self.pool.fetchrow(
            """UPDATE users SET display_name=$2, registered=TRUE, registered_at=COALESCE(registered_at, now()),
               updated_at=now() WHERE telegram_id=$1 RETURNING *""", telegram_id, display_name)
        return _user(r)

    async def set_user_status(self, telegram_id: int, status: str) -> None:
        await self.pool.execute("UPDATE users SET status=$2, updated_at=now() WHERE telegram_id=$1", telegram_id, status)

    async def set_bot_blocked(self, telegram_id: int, blocked: bool) -> None:
        await self.pool.execute("UPDATE users SET bot_blocked=$2, updated_at=now() WHERE telegram_id=$1",
                                telegram_id, blocked)

    async def set_user_state(self, telegram_id: int, state: str | None, data: dict[str, Any] | None = None,
                             ttl: float = 900) -> None:
        if state is None:
            await self.pool.execute("DELETE FROM user_states WHERE telegram_id=$1", telegram_id)
            return
        await self.pool.execute(
            """INSERT INTO user_states(telegram_id, state, data, expires_at) VALUES ($1,$2,$3,$4)
               ON CONFLICT (telegram_id) DO UPDATE SET state=EXCLUDED.state, data=EXCLUDED.data,
                 expires_at=EXCLUDED.expires_at""", telegram_id, state, data or {}, dt(time.time() + ttl))

    async def get_user_state(self, telegram_id: int) -> tuple[str | None, dict[str, Any]]:
        r = await self.pool.fetchrow("SELECT state, data FROM user_states WHERE telegram_id=$1 AND expires_at > now()",
                                     telegram_id)
        return (r["state"], dict(r["data"] or {})) if r else (None, {})

    # ---- wallets
    async def add_wallet(self, user_id: int, address_raw: str, address_friendly: str, *, label: str | None,
                         status: str, method: str, public_key_hex: str | None = None) -> Wallet:
        async with self.pool.acquire() as c, c.transaction():
            has_default = await c.fetchval(
                "SELECT EXISTS(SELECT 1 FROM wallets WHERE user_id=$1 AND is_default AND status<>'removed')", user_id)
            r = await c.fetchrow(
                """INSERT INTO wallets(user_id, address_raw, address_friendly, label, status, method, public_key_hex,
                     is_default, verified_at) VALUES ($1,$2,$3,$4,$5,$6,$7,$8, CASE WHEN $5='verified' THEN now() END)
                   ON CONFLICT (user_id, address_raw) DO UPDATE SET
                     status = CASE WHEN EXCLUDED.status='verified' THEN 'verified'
                                   WHEN wallets.status='removed' THEN EXCLUDED.status ELSE wallets.status END,
                     method = CASE WHEN EXCLUDED.status='verified' THEN EXCLUDED.method ELSE wallets.method END,
                     public_key_hex = CASE WHEN EXCLUDED.status='verified' THEN EXCLUDED.public_key_hex
                                           ELSE wallets.public_key_hex END,
                     verified_at = CASE WHEN EXCLUDED.status='verified' THEN now() ELSE wallets.verified_at END,
                     label = COALESCE(EXCLUDED.label, wallets.label)
                   RETURNING *""",
                user_id, address_raw, address_friendly, label, status, method, public_key_hex, not has_default)
            return _wallet(r)

    async def list_wallets(self, user_id: int, include_removed: bool = False) -> list[Wallet]:
        rows = await self.pool.fetch("SELECT * FROM wallets WHERE user_id=$1 AND ($2 OR status<>'removed') ORDER BY id",
                                     user_id, include_removed)
        return [_wallet(r) for r in rows]

    async def get_wallet(self, wallet_id: int) -> Wallet | None:
        r = await self.pool.fetchrow("SELECT * FROM wallets WHERE id=$1", wallet_id)
        return _wallet(r) if r else None

    async def set_default_wallet(self, user_id: int, wallet_id: int) -> bool:
        async with self.pool.acquire() as c, c.transaction():
            ok = await c.fetchval("SELECT 1 FROM wallets WHERE id=$1 AND user_id=$2 AND status<>'removed' FOR UPDATE",
                                  wallet_id, user_id)
            if not ok:
                return False
            await c.execute("UPDATE wallets SET is_default=FALSE WHERE user_id=$1 AND is_default", user_id)
            await c.execute("UPDATE wallets SET is_default=TRUE WHERE id=$1", wallet_id)
            return True

    async def remove_wallet(self, user_id: int, wallet_id: int) -> bool:
        r = await self.pool.execute("UPDATE wallets SET status='removed', is_default=FALSE WHERE id=$1 AND user_id=$2",
                                    wallet_id, user_id)
        return r.endswith(" 1")

    async def add_wallet_observation(self, user_id: int, address_raw: str, source: str, intent_id: str,
                                     tx_hash: str | None) -> None:
        await self.pool.execute(
            """INSERT INTO wallet_observations(user_id, address_raw, source, intent_id, tx_hash) VALUES ($1,$2,$3,$4,$5)
               ON CONFLICT DO NOTHING""", user_id, address_raw, source, U(intent_id), tx_hash)

    async def list_wallet_observations(self, user_id: int) -> list[dict[str, Any]]:
        rows = await self.pool.fetch("SELECT * FROM wallet_observations WHERE user_id=$1 ORDER BY id DESC LIMIT 50",
                                     user_id)
        return [{"user_id": r["user_id"], "address_raw": r["address_raw"], "source": r["source"],
                 "intent_id": str(r["intent_id"]), "tx_hash": r["tx_hash"], "at": ep(r["observed_at"])} for r in rows]

    # ---- challenges
    async def create_challenge(self, ch: Challenge) -> Challenge:
        try:
            await self.pool.execute(
                """INSERT INTO sign_challenges(id, user_id, purpose, payload_text, network, created_at, expires_at)
                   VALUES ($1,$2,$3,$4,$5,$6,$7)""", ch.id, ch.user_id, ch.purpose, ch.payload_text, ch.network,
                dt(ch.created_at), dt(ch.expires_at))
        except asyncpg.UniqueViolationError as exc:
            raise DuplicateError("challenge") from exc
        return ch

    async def get_challenge(self, challenge_id: str) -> Challenge | None:
        r = await self.pool.fetchrow("SELECT * FROM sign_challenges WHERE id=$1", challenge_id)
        if not r:
            return None
        return Challenge(r["id"], r["user_id"], r["purpose"], r["payload_text"], r["network"], ep(r["created_at"]) or 0,
                         ep(r["expires_at"]) or 0, ep(r["used_at"]), r["chat_id"], r["message_id"], r["result"],
                         r["address_raw"], int(r["amount_nano"]) if r["amount_nano"] is not None else None)

    async def create_micropay_challenge(self, ch: Challenge, now: float) -> tuple[Challenge, str]:
        async with self.pool.acquire() as c, c.transaction():
            # Serialize per address so two concurrent starts cannot both create a challenge.
            await c.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"micropay:{ch.address_raw}")
            r = await c.fetchrow(
                """SELECT id, user_id FROM sign_challenges WHERE purpose='micro_payment' AND address_raw=$1
                   AND used_at IS NULL AND expires_at > $2 ORDER BY created_at DESC LIMIT 1""",
                ch.address_raw, dt(now))
            if r is not None:
                existing = await self.get_challenge(r["id"])
                if existing is None:  # pragma: no cover - row seen above inside the same transaction
                    raise DuplicateError("challenge")
                return existing, ("existing" if r["user_id"] == ch.user_id else "busy")
            await c.execute(
                """INSERT INTO sign_challenges(id, user_id, purpose, payload_text, network, created_at, expires_at,
                     address_raw, amount_nano) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)""",
                ch.id, ch.user_id, ch.purpose, ch.payload_text, ch.network, dt(ch.created_at), dt(ch.expires_at),
                ch.address_raw, D(ch.amount_nano))
            return ch, "created"

    async def set_challenge_message(self, challenge_id: str, chat_id: int, message_id: int) -> None:
        await self.pool.execute("UPDATE sign_challenges SET chat_id=$2, message_id=$3 WHERE id=$1",
                                challenge_id, chat_id, message_id)

    async def consume_challenge_verify_wallet(self, challenge_id: str, user_id: int, now: float,
                                              address_raw: str, address_friendly: str,
                                              public_key_hex: str | None, method: str = "sign_data") -> Wallet | None:
        async with self.pool.acquire() as c, c.transaction():
            ok = await c.fetchval(
                """UPDATE sign_challenges SET used_at=$3, result='verified'
                   WHERE id=$1 AND user_id=$2 AND used_at IS NULL AND expires_at > $3 RETURNING id""",
                challenge_id, user_id, dt(now))
            if not ok:
                return None
            has_default = await c.fetchval(
                "SELECT EXISTS(SELECT 1 FROM wallets WHERE user_id=$1 AND is_default AND status<>'removed')", user_id)
            r = await c.fetchrow(
                """INSERT INTO wallets(user_id, address_raw, address_friendly, status, method, public_key_hex, is_default,
                     verified_at) VALUES ($1,$2,$3,'verified',$6,$4,$5,now())
                   ON CONFLICT (user_id, address_raw) DO UPDATE SET status='verified', method=EXCLUDED.method,
                     public_key_hex=COALESCE(EXCLUDED.public_key_hex, wallets.public_key_hex), verified_at=now()
                   RETURNING *""",
                user_id, address_raw, address_friendly, public_key_hex, not has_default, method)
            return _wallet(r)

    async def fail_challenge(self, challenge_id: str, result: str) -> None:
        await self.pool.execute("UPDATE sign_challenges SET result=$2 WHERE id=$1 AND used_at IS NULL",
                                challenge_id, result[:300])

    # ---- links
    async def create_link(self, link: PaymentLink) -> PaymentLink:
        try:
            r = await self.pool.fetchrow(
                """INSERT INTO payment_links(code, owner_user_id, wallet_id, recipient_address_raw, title,
                   fixed_amount_nano) VALUES ($1,$2,$3,$4,$5,$6) RETURNING *""",
                link.code, link.owner_user_id, link.wallet_id, link.recipient_address_raw, link.title,
                D(link.fixed_amount_nano))
        except asyncpg.UniqueViolationError as exc:
            raise DuplicateError("link code") from exc
        return _link(r)

    async def get_link_by_code(self, code: str) -> PaymentLink | None:
        r = await self.pool.fetchrow("SELECT * FROM payment_links WHERE code=$1", code)
        return _link(r) if r else None

    async def get_link(self, link_id: int) -> PaymentLink | None:
        r = await self.pool.fetchrow("SELECT * FROM payment_links WHERE id=$1", link_id)
        return _link(r) if r else None

    async def list_links(self, owner_user_id: int) -> list[PaymentLink]:
        rows = await self.pool.fetch("""SELECT * FROM payment_links WHERE owner_user_id=$1 AND status<>'deleted'
                                        ORDER BY id DESC LIMIT 300""", owner_user_id)
        return [_link(r) for r in rows]

    async def set_link_status(self, link_id: int, owner_user_id: int | None, status: str) -> bool:
        r = await self.pool.execute(
            "UPDATE payment_links SET status=$3 WHERE id=$1 AND ($2::bigint IS NULL OR owner_user_id=$2)",
            link_id, owner_user_id, status)
        return r.endswith(" 1")

    # ---- intents
    _INS_INTENT = """INSERT INTO payment_intents(id, tracking_code, comment, parent_id, link_id, payer_user_id,
        recipient_user_id, recipient_address_raw, amount_nano, asset, network, status, status_reason, payer_identity,
        payer_name_snapshot, payer_username_snapshot, recipient_name_snapshot, sender_address_raw, matched_tx_hash,
        received_nano, expires_at, chain_time, provider)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22,$23) RETURNING *"""

    def _intent_args(self, it: Intent) -> list[Any]:
        return [U(it.id), it.tracking_code, it.comment, U(it.parent_id), it.link_id, it.payer_user_id,
                it.recipient_user_id, it.recipient_address_raw, D(it.amount_nano), it.asset, it.network, it.status,
                it.status_reason, it.payer_identity, it.payer_name_snapshot, it.payer_username_snapshot,
                it.recipient_name_snapshot, it.sender_address_raw, it.matched_tx_hash, D(it.received_nano),
                dt(it.expires_at), it.chain_time, it.provider]

    async def create_intent(self, intent: Intent, actor: str) -> Intent:
        if not intent.id:
            intent.id = str(uuid.uuid4())
        async with self.pool.acquire() as c:
            try:
                async with c.transaction():
                    r = await c.fetchrow(self._INS_INTENT, *self._intent_args(intent))
                    await c.execute("INSERT INTO payment_events(intent_id, to_status, reason, actor) VALUES ($1,$2,$3,$4)",
                                    r["id"], r["status"], "created", actor)
                    return _intent(r)
            except asyncpg.UniqueViolationError as exc:
                if getattr(exc, "constraint_name", "") == "payment_intents_one_open_per_link" and intent.link_id:
                    existing = await self.find_open_intent(intent.payer_user_id or 0, intent.link_id, conn=c)
                    if existing:
                        return existing
                raise DuplicateError(getattr(exc, "constraint_name", "unique")) from exc

    async def get_intent(self, intent_id: str) -> Intent | None:
        try:
            r = await self.pool.fetchrow("SELECT * FROM payment_intents WHERE id=$1", U(intent_id))
        except ValueError:
            return None
        return _intent(r) if r else None

    async def get_intent_by_tracking(self, tracking_code: str) -> Intent | None:
        r = await self.pool.fetchrow("SELECT * FROM payment_intents WHERE tracking_code=$1", tracking_code)
        return _intent(r) if r else None

    async def get_intent_by_comment(self, comment: str) -> Intent | None:
        r = await self.pool.fetchrow("SELECT * FROM payment_intents WHERE comment=$1 AND parent_id IS NULL", comment)
        return _intent(r) if r else None

    async def find_open_intent(self, payer_user_id: int, link_id: int, conn: Any = None) -> Intent | None:
        r = await (conn or self.pool).fetchrow(
            f"""SELECT * FROM payment_intents WHERE payer_user_id=$1 AND link_id=$2 AND parent_id IS NULL
                AND status IN {OPEN_SQL} LIMIT 1""", payer_user_id, link_id)
        return _intent(r) if r else None

    async def count_open_intents(self, payer_user_id: int) -> int:
        return int(await self.pool.fetchval(
            f"SELECT count(*) FROM payment_intents WHERE payer_user_id=$1 AND status IN {OPEN_SQL}", payer_user_id))

    async def reserve_attempt(self, intent_id: str, expected_valid_until: int | None, new_valid_until: int,
                              now: float) -> Intent | None:
        async with self.pool.acquire() as c, c.transaction():
            r = await c.fetchrow("SELECT * FROM payment_intents WHERE id=$1 FOR UPDATE", U(intent_id))
            if r is None or r["tx_valid_until"] != expected_valid_until or r["status"] not in ("created", "awaiting_payment"):
                return None
            new = await c.fetchrow(
                """UPDATE payment_intents SET tx_valid_until=$2, attempt_no=attempt_no+1, updated_at=now(),
                   status='awaiting_payment', version=version+1 WHERE id=$1 RETURNING *""", U(intent_id), new_valid_until)
            if r["status"] == "created":
                await c.execute("""INSERT INTO payment_events(intent_id, from_status, to_status, reason, actor)
                                   VALUES ($1,'created','awaiting_payment','transaction issued','bot')""", U(intent_id))
            return _intent(new)

    async def set_widget_message(self, intent_id: str, chat_id: int, message_id: int) -> None:
        await self.pool.execute("UPDATE payment_intents SET widget_chat_id=$2, widget_message_id=$3 WHERE id=$1",
                                U(intent_id), chat_id, message_id)

    async def _transition_c(self, c: Any, r: Any, to_status: str, reason: str | None, actor: str,
                            extra_sql: str = "", extra_args: list[Any] | None = None) -> Any:
        if r["status"] == to_status and not extra_sql:
            return r
        if r["status"] != to_status:
            assert_transition(r["status"], to_status)
        args = [r["id"], to_status, reason] + (extra_args or [])
        new = await c.fetchrow(
            f"""UPDATE payment_intents SET status=$2, status_reason=$3, updated_at=now(), version=version+1
                {extra_sql} WHERE id=$1 RETURNING *""", *args)
        if r["status"] != to_status:
            await c.execute("INSERT INTO payment_events(intent_id, from_status, to_status, reason, actor) VALUES ($1,$2,$3,$4,$5)",
                            r["id"], r["status"], to_status, reason, actor)
        return new

    async def _notify_c(self, c: Any, intent_id: Any, items: list[tuple[str, int]]) -> None:
        for kind, uid in items:
            await c.execute("""INSERT INTO notifications(intent_id, user_id, kind) VALUES ($1,$2,$3)
                               ON CONFLICT (intent_id, kind, user_id) DO NOTHING""", intent_id, uid, kind)

    async def transition(self, intent_id: str, to_status: str, reason: str | None, actor: str,
                         *, expected: set[str] | None = None, notify: list[tuple[str, int, str]] | None = None
                         ) -> Intent | None:
        async with self.pool.acquire() as c, c.transaction():
            r = await c.fetchrow("SELECT * FROM payment_intents WHERE id=$1 FOR UPDATE", U(intent_id))
            if r is None or (expected is not None and r["status"] not in expected):
                return None
            extra = ", submitted_at = COALESCE(submitted_at, now())" if to_status == "submitted" else ""
            if to_status in ("confirmed", "overpaid"):
                extra += ", confirmed_at = COALESCE(confirmed_at, now())"
            new = await self._transition_c(c, r, to_status, reason, actor, extra)
            await self._notify_c(c, r["id"], [(k, u) for k, u, *_ in (notify or [])])
            return _intent(new)

    async def list_events(self, intent_id: str) -> list[PaymentEvent]:
        rows = await self.pool.fetch("SELECT * FROM payment_events WHERE intent_id=$1 ORDER BY id", U(intent_id))
        return [PaymentEvent(str(r["intent_id"]), r["from_status"], r["to_status"], r["reason"], r["actor"],
                             ep(r["at"]) or 0) for r in rows]

    async def list_expirable(self, now: float, limit: int = 100) -> list[Intent]:
        rows = await self.pool.fetch(
            f"SELECT * FROM payment_intents WHERE status IN {OPEN_SQL} AND expires_at <= $1 ORDER BY expires_at LIMIT $2",
            dt(now), limit)
        return [_intent(r) for r in rows]

    async def list_scan_accounts(self) -> list[tuple[str, bool]]:
        rows = await self.pool.fetch(
            f"""SELECT recipient_address_raw AS a, bool_or(status IN {OPEN_SQL}) AS o FROM payment_intents
                WHERE parent_id IS NULL AND (status IN {OPEN_SQL}
                      OR (status='expired' AND updated_at > now() - interval '7 days'))
                GROUP BY 1
                UNION ALL SELECT DISTINCT recipient_address_raw, FALSE FROM payment_links WHERE status='active'""")
        acc: dict[str, bool] = {}
        for r in rows:
            acc[r["a"]] = acc.get(r["a"], False) or bool(r["o"])
        return sorted(acc.items())

    async def accept_terms(self, telegram_id: int, now: float) -> None:
        await self.pool.execute(
            "UPDATE users SET terms_accepted_at=COALESCE(terms_accepted_at, $2), updated_at=now() WHERE telegram_id=$1",
            telegram_id, dt(now))

    async def count_link_paid(self, link_id: int) -> int:
        return int(await self.pool.fetchval(
            "SELECT count(*) FROM payment_intents WHERE link_id=$1 AND status IN ('confirmed','overpaid')", link_id))

    async def verified_wallet_owners(self, address_raw: str) -> list[int]:
        rows = await self.pool.fetch(
            "SELECT DISTINCT user_id FROM wallets WHERE address_raw=$1 AND status='verified' ORDER BY user_id",
            address_raw)
        return [int(r["user_id"]) for r in rows]

    async def open_intents_for(self, payer_user_id: int, recipient_address_raw: str) -> list[Intent]:
        rows = await self.pool.fetch(
            f"""SELECT * FROM payment_intents WHERE payer_user_id=$1 AND recipient_address_raw=$2
                AND parent_id IS NULL AND status IN {OPEN_SQL}""", payer_user_id, recipient_address_raw)
        return [_intent(r) for r in rows]

    async def list_user_payments(self, user_id: int, limit: int = 10) -> list[Intent]:
        rows = await self.pool.fetch(
            """SELECT * FROM payment_intents WHERE payer_user_id=$1 OR recipient_user_id=$1
               ORDER BY created_at DESC LIMIT $2""", user_id, limit)
        return [_intent(r) for r in rows]

    # ---- reports
    async def record_sent_report(self, intent_id: str, user_id: int, msg_hash: str, wallet_raw: str,
                                 query_id: str | None, now: float) -> tuple[SentReport, bool]:
        r = await self.pool.fetchrow(
            """INSERT INTO sent_reports(intent_id, user_id, msg_hash, wallet_address_raw, query_id, received_at)
               VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT (msg_hash) DO NOTHING RETURNING *""",
            U(intent_id), user_id, msg_hash, wallet_raw, query_id, dt(now))
        if r:
            return _report(r), True
        r = await self.pool.fetchrow("SELECT * FROM sent_reports WHERE msg_hash=$1", msg_hash)
        return _report(r), False

    async def get_sent_report(self, report_id: int) -> SentReport | None:
        r = await self.pool.fetchrow("SELECT * FROM sent_reports WHERE id=$1", report_id)
        return _report(r) if r else None

    async def list_sent_reports(self, intent_id: str) -> list[SentReport]:
        rows = await self.pool.fetch("SELECT * FROM sent_reports WHERE intent_id=$1 ORDER BY id", U(intent_id))
        return [_report(r) for r in rows]

    async def set_report_status(self, report_id: int, status: str, detail: str | None) -> None:
        await self.pool.execute("UPDATE sent_reports SET status=$2, detail=$3 WHERE id=$1", report_id, status, detail)

    # ---- chain evidence
    async def get_tx(self, tx_hash: str, conn: Any = None) -> StoredTx | None:
        r = await (conn or self.pool).fetchrow("SELECT * FROM transactions WHERE tx_hash=$1", tx_hash)
        if not r:
            return None
        return StoredTx(r["tx_hash"], r["account_raw"], int(r["lt"]), r["utime"], r["source_raw"], num(r["value_nano"]),
                        r["comment"], r["provider"], str(r["intent_id"]) if r["intent_id"] else None, r["match_status"],
                        r["reason"], r["mc_block_seqno"], r["ext_msg_hash"], ep(r["recorded_at"]) or 0,
                        dict(r["summary"] or {}))

    async def _insert_tx(self, c: Any, tx: ChainTx, intent_id: Any, match: str, reason: str | None,
                         ext: str | None) -> None:
        m = tx.in_msg
        await c.execute(
            """INSERT INTO transactions(tx_hash, account_raw, lt, utime, source_raw, value_nano, comment, provider,
               intent_id, match_status, reason, mc_block_seqno, ext_msg_hash, summary)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14)""",
            tx.hash_hex, tx.account_raw, D(tx.lt), tx.utime, m.source_raw if m else None,
            D(m.value_nano) if m else None, m.comment if m else None, tx.provider, intent_id, match, reason,
            tx.mc_block_seqno, ext, tx.summary())

    async def apply_verdict(self, intent_id: str, tx: ChainTx | None, verdict: Verdict, *, attested: bool,
                            allow_comment_only: bool, actor: str, admin_ids: frozenset[int],
                            report_id: int | None = None, ext_msg_hash: str | None = None,
                            now: float, wallet_verified: bool = False) -> ApplyResult:
        async with self.pool.acquire() as c, c.transaction():
            r = await c.fetchrow("SELECT * FROM payment_intents WHERE id=$1 FOR UPDATE", U(intent_id))
            it = _intent(r)
            existing = await self.get_tx(tx.hash_hex, c) if tx else None
            plan = plan_apply(it, existing, tx, verdict, attested=attested, allow_comment_only=allow_comment_only,
                              wallet_verified=wallet_verified)

            async def rep(status: str, detail: str | None) -> None:
                if report_id:
                    await c.execute("UPDATE sent_reports SET status=$2, detail=$3 WHERE id=$1", report_id, status, detail)

            if plan.action == "conflict":
                await c.execute("""INSERT INTO reconciliation_logs(intent_id, action, result, details)
                                   VALUES ($1,'conflict',$2,$3)""", r["id"], plan.note, {"tx": tx.hash_hex if tx else None})
                await rep("mismatch", plan.note)
                return ApplyResult(False, intent_id, it.status, note=plan.note)
            if plan.action == "noop":
                if verdict.is_payment:
                    await rep("matched", None)
                return ApplyResult(False, intent_id, it.status, note=plan.note)
            if plan.action == "upgrade":
                await c.execute("UPDATE payment_intents SET payer_identity='telegram_attested' WHERE id=$1", r["id"])
                if plan.upgrade_to:
                    r2 = await c.fetchrow("SELECT * FROM payment_intents WHERE id=$1", r["id"])
                    extra = ", confirmed_at = now()" if plan.upgrade_to in ("confirmed", "overpaid") else ""
                    await self._transition_c(c, r2, plan.upgrade_to, "attested by widget sent_transaction", actor, extra)
                    items = ([("payer", "payer_receipt"), ("recipient", "recipient_receipt"), ("payer", "widget_update")]
                             + ([("admins", "admin_alert")] if plan.upgrade_to == "overpaid" else [])
                             if plan.upgrade_to in ("confirmed", "overpaid") else
                             [("payer", "payer_notice"), ("recipient", "recipient_notice")])
                    await self._notify_c(c, r["id"], audience(items, it, admin_ids))
                await rep("matched", None)
                st = await c.fetchval("SELECT status FROM payment_intents WHERE id=$1", r["id"])
                return ApplyResult(True, intent_id, st, note=plan.note)
            d = plan.decision
            if d is None:
                raise RuntimeError("verdict plan without decision")
            if plan.action == "child":
                if tx is None:
                    raise RuntimeError("duplicate plan without transaction")
                n = int(await c.fetchval("SELECT count(*) FROM payment_intents WHERE parent_id=$1", r["id"])) + 1
                child = Intent(str(uuid.uuid4()), f"{it.tracking_code}-D{n}", f"{it.comment}-D{n}", it.recipient_user_id,
                               it.recipient_address_raw, it.amount_nano, S.DUPLICATE.value, link_id=it.link_id,
                               parent_id=it.id, payer_user_id=it.payer_user_id, status_reason=d.reason,
                               payer_identity="telegram_attested" if attested else "unproven",
                               payer_name_snapshot=it.payer_name_snapshot,
                               payer_username_snapshot=it.payer_username_snapshot,
                               recipient_name_snapshot=it.recipient_name_snapshot, sender_address_raw=verdict.sender_raw,
                               matched_tx_hash=tx.hash_hex, received_nano=verdict.received_nano, expires_at=it.expires_at,
                               chain_time=tx.utime, provider=tx.provider)
                cr = await c.fetchrow(self._INS_INTENT, *self._intent_args(child))
                await self._insert_tx(c, tx, cr["id"], "duplicate", d.reason, ext_msg_hash)
                await c.execute("INSERT INTO payment_events(intent_id, to_status, reason, actor) VALUES ($1,$2,$3,$4)",
                                cr["id"], S.DUPLICATE.value, d.reason, actor)
                await self._notify_c(c, cr["id"], audience(d.notify, child, admin_ids))
                await rep("matched", "duplicate")
                return ApplyResult(True, intent_id, it.status, child_id=str(cr["id"]), note=d.reason)
            if tx is not None:
                bind_id = r["id"] if (d.bind_tx or d.match_status != "ignored") else None
                await self._insert_tx(c, tx, bind_id, d.match_status, d.reason, ext_msg_hash)
            sets, args = [], []
            if d.bind_tx and tx is not None:
                sets += ["matched_tx_hash=$%d", "received_nano=$%d", "sender_address_raw=$%d", "chain_time=$%d",
                         "provider=$%d"]
                args += [tx.hash_hex, D(verdict.received_nano), verdict.sender_raw, tx.utime, tx.provider]
            if d.identity:
                sets.append("payer_identity=$%d")
                args.append(d.identity)
            if sets:
                parts = [s % (i + 2) for i, s in enumerate(sets)]
                r = await c.fetchrow(f"UPDATE payment_intents SET {', '.join(parts)} WHERE id=$1 RETURNING *",
                                     r["id"], *args)
            changed = False
            if d.new_status is not None:
                extra = ", confirmed_at = now()" if d.new_status.value in ("confirmed", "overpaid") else ""
                r = await self._transition_c(c, r, d.new_status.value, d.reason, actor, extra)
                await self._notify_c(c, r["id"], audience(d.notify, _intent(r), admin_ids))
                changed = True
            await rep("matched" if verdict.is_payment else ("failed" if verdict.outcome.value == "failed" else "mismatch"),
                      verdict.reason)
            return ApplyResult(changed, intent_id, r["status"], note=d.reason)

    async def record_unsolicited(self, tx: ChainTx, recipient_user_id: int | None, reason: str,
                                 admin_ids: frozenset[int], alert: bool, now: float) -> ApplyResult | None:
        m = tx.in_msg
        code = "AN" + tx.hash_hex[:24].upper()
        it = Intent(str(uuid.uuid4()), code, code, recipient_user_id, tx.account_raw, (m.value_nano or 0) if m else 0,
                    S.ANONYMOUS.value, payer_identity="anonymous", status_reason=reason,
                    sender_address_raw=m.source_raw if m else None, matched_tx_hash=tx.hash_hex,
                    received_nano=m.value_nano if m else None, expires_at=now, chain_time=tx.utime, provider=tx.provider)
        async with self.pool.acquire() as c, c.transaction():
            if await c.fetchval("SELECT 1 FROM transactions WHERE tx_hash=$1", tx.hash_hex):
                return None
            r = await c.fetchrow(self._INS_INTENT, *self._intent_args(it))
            await self._insert_tx(c, tx, r["id"], "anonymous", reason, None)
            await c.execute("INSERT INTO payment_events(intent_id, to_status, reason, actor) VALUES ($1,$2,$3,'scanner')",
                            r["id"], S.ANONYMOUS.value, reason)
            items = [("recipient", "recipient_notice")] + ([("admins", "admin_alert")] if alert else [])
            await self._notify_c(c, r["id"], audience(items, it, admin_ids))
            return ApplyResult(True, str(r["id"]), it.status, note=reason)

    async def get_cursor(self, account_raw: str) -> Cursor | None:
        r = await self.pool.fetchrow("SELECT * FROM account_cursors WHERE account_raw=$1", account_raw)
        return Cursor(r["account_raw"], int(r["last_lt"]), r["last_tx_hash"], r["min_utime"], r["scanned_until"]) if r else None

    async def save_cursor(self, cursor: Cursor) -> None:
        await self.pool.execute(
            """INSERT INTO account_cursors(account_raw, last_lt, last_tx_hash, min_utime, scanned_until)
               VALUES ($1,$2,$3,$4,$5) ON CONFLICT (account_raw) DO UPDATE SET last_lt=EXCLUDED.last_lt,
               last_tx_hash=EXCLUDED.last_tx_hash, min_utime=EXCLUDED.min_utime,
               scanned_until=EXCLUDED.scanned_until, updated_at=now()""",
            cursor.account_raw, D(cursor.last_lt), cursor.last_tx_hash, cursor.min_utime, cursor.scanned_until)

    async def recipient_user_for_account(self, account_raw: str) -> int | None:
        return await self.pool.fetchval(
            "SELECT owner_user_id FROM payment_links WHERE recipient_address_raw=$1 ORDER BY id DESC LIMIT 1", account_raw)

    # ---- jobs
    async def enqueue_job(self, kind: str, ref: str, run_at: float, created_at: float | None = None) -> Job:
        r = await self.pool.fetchrow(
            """INSERT INTO jobs(kind, ref, next_run_at, created_at) VALUES ($1,$2,$3, COALESCE($4, now()))
               ON CONFLICT (kind, ref) WHERE status IN ('queued','running')
               DO UPDATE SET next_run_at = LEAST(jobs.next_run_at, EXCLUDED.next_run_at), updated_at=now()
               RETURNING *""", kind, ref, dt(run_at), dt(created_at) if created_at is not None else None)
        return _job(r)

    async def has_open_job(self, kind: str, ref_prefix: str) -> bool:
        return bool(await self.pool.fetchval(
            """SELECT EXISTS(SELECT 1 FROM jobs WHERE kind=$1 AND status IN ('queued','running')
                              AND left(ref, length($2)) = $2)""", kind, ref_prefix))

    async def claim_jobs(self, now: float, limit: int, lease: float) -> list[Job]:
        rows = await self.pool.fetch(
            """UPDATE jobs SET status='running', locked_until=$2, attempts=attempts+1, updated_at=now()
               WHERE id IN (SELECT id FROM jobs WHERE next_run_at <= $1
                              AND (status='queued' OR (status='running' AND locked_until < $1))
                            ORDER BY next_run_at LIMIT $3 FOR UPDATE SKIP LOCKED)
               RETURNING *""", dt(now), dt(now + lease), limit)
        return [_job(r) for r in rows]

    async def finish_job(self, job_id: int, done: bool, error: str | None, next_run_at: float | None,
                         dead: bool = False) -> None:
        status = "done" if done else ("dead" if dead else "queued")
        await self.pool.execute(
            """UPDATE jobs SET status=$2, last_error=$3, locked_until=NULL, next_run_at=COALESCE($4, next_run_at),
               updated_at=now() WHERE id=$1""", job_id, status, error, dt(next_run_at))

    # ---- notifications
    async def add_notifications(self, intent_id: str, items: list[tuple[str, int]]) -> None:
        async with self.pool.acquire() as c:
            await self._notify_c(c, U(intent_id), items)

    async def due_notifications(self, now: float, limit: int) -> list[Notification]:
        rows = await self.pool.fetch(
            "SELECT * FROM notifications WHERE status='pending' AND next_at <= $1 ORDER BY id LIMIT $2", dt(now), limit)
        return [_notif(r) for r in rows]

    async def mark_notification(self, notif_id: int, status: str, error: str | None, next_at: float | None) -> None:
        await self.pool.execute(
            """UPDATE notifications SET status=$2, last_error=$3, attempts=attempts+1,
               next_at=COALESCE($4, next_at), sent_at=CASE WHEN $2='sent' THEN now() ELSE sent_at END WHERE id=$1""",
            notif_id, status, error, dt(next_at))

    # ---- audit / settings
    async def audit(self, actor: int | None, action: str, target_type: str, target_id: str | None,
                    details: dict[str, Any] | None = None) -> None:
        await self.pool.execute("INSERT INTO audit_logs(actor, action, target_type, target_id, details) VALUES ($1,$2,$3,$4,$5)",
                                actor, action, target_type, target_id, details or {})

    async def get_setting(self, key: str) -> Any:
        return await self.pool.fetchval("SELECT value FROM system_settings WHERE key=$1", key)

    async def set_setting(self, key: str, value: Any, actor: int | None = None) -> None:
        await self.pool.execute(
            """INSERT INTO system_settings(key, value, updated_by) VALUES ($1,$2,$3)
               ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=now(), updated_by=EXCLUDED.updated_by""",
            key, value, actor)

    async def log_reconciliation(self, intent_id: str | None, provider: str | None, action: str, result: str,
                                 details: dict[str, Any] | None = None) -> None:
        await self.pool.execute(
            "INSERT INTO reconciliation_logs(intent_id, provider, action, result, details) VALUES ($1,$2,$3,$4,$5)",
            U(intent_id), provider, action, result[:300], details or {})

    # ---- admin
    async def admin_search_users(self, query: str, limit: int = 10) -> list[User]:
        q = query.strip().lstrip("@")
        if q.isdigit():
            rows = await self.pool.fetch("SELECT * FROM users WHERE telegram_id=$1", int(q))
        else:
            rows = await self.pool.fetch("SELECT * FROM users WHERE lower(username)=lower($1) LIMIT $2", q, limit)
        return [_user(r) for r in rows]

    async def admin_list_users(self, status: str, offset: int, limit: int) -> list[User]:
        rows = await self.pool.fetch("SELECT * FROM users WHERE status=$1 ORDER BY updated_at DESC OFFSET $2 LIMIT $3",
                                     status, offset, limit)
        return [_user(r) for r in rows]

    async def admin_find_payments(self, field: str, value: str, limit: int = 10) -> list[Intent]:
        v = value.strip()
        if field == "tracking":
            rows = await self.pool.fetch("SELECT * FROM payment_intents WHERE upper(tracking_code)=upper($1)", v)
        elif field == "tx":
            rows = await self.pool.fetch(
                """SELECT p.* FROM payment_intents p JOIN transactions t ON t.intent_id=p.id
                   WHERE t.tx_hash=lower($1)""", v)
        elif field == "msg":
            rows = await self.pool.fetch(
                "SELECT p.* FROM payment_intents p JOIN sent_reports s ON s.intent_id=p.id WHERE s.msg_hash=lower($1)", v)
        elif field == "user" and v.isdigit():
            rows = await self.pool.fetch(
                """SELECT * FROM payment_intents WHERE payer_user_id=$1 OR recipient_user_id=$1
                   ORDER BY created_at DESC LIMIT $2""", int(v), limit)
        else:
            rows = []
        return [_intent(r) for r in rows[:limit]]

    async def admin_list_payments(self, status: str | None, offset: int, limit: int) -> tuple[list[Intent], int]:
        rows = await self.pool.fetch(
            """SELECT *, count(*) OVER () AS total FROM payment_intents WHERE ($1::text IS NULL OR status=$1)
               ORDER BY created_at DESC OFFSET $2 LIMIT $3""", status, offset, limit)
        total = int(rows[0]["total"]) if rows else int(await self.pool.fetchval(
            "SELECT count(*) FROM payment_intents WHERE ($1::text IS NULL OR status=$1)", status))
        return [_intent(r) for r in rows], total

    async def admin_counts(self) -> dict[str, Any]:
        by = {r["status"]: int(r["n"]) for r in await self.pool.fetch(
            "SELECT status, count(*) AS n FROM payment_intents GROUP BY status")}
        r = await self.pool.fetchrow(
            """SELECT (SELECT count(*) FROM sent_reports WHERE status='pending') AS pending_reports,
                      (SELECT count(*) FROM jobs WHERE status IN ('queued','running')) AS jobs_queued,
                      (SELECT count(*) FROM jobs WHERE status='queued' AND attempts > 1) AS jobs_retrying,
                      (SELECT count(*) FROM jobs WHERE status='dead') AS jobs_dead,
                      (SELECT count(*) FROM notifications WHERE status='pending') AS notif_pending,
                      (SELECT count(*) FROM notifications WHERE status LIKE 'failed%') AS notif_failed,
                      (SELECT count(*) FROM system_events WHERE level IN ('ERROR','CRITICAL')
                         AND at > now() - interval '24 hours') AS errors_24h,
                      (SELECT count(*) FROM users) AS users""")
        out: dict[str, Any] = {k: int(v) for k, v in dict(r).items()}
        out["by_status"] = by
        return out

    async def admin_list_jobs(self, limit: int = 15) -> list[Job]:
        rows = await self.pool.fetch(
            """SELECT * FROM jobs WHERE status IN ('queued','running','dead')
               ORDER BY (status='dead') DESC, attempts DESC, next_run_at LIMIT $1""", limit)
        return [_job(r) for r in rows]

    async def admin_failed_notifications(self, limit: int = 15) -> list[Notification]:
        rows = await self.pool.fetch("SELECT * FROM notifications WHERE status LIKE 'failed%' ORDER BY id DESC LIMIT $1",
                                     limit)
        return [_notif(r) for r in rows]

    async def admin_recon_logs(self, intent_id: str, limit: int = 8) -> list[dict[str, Any]]:
        rows = await self.pool.fetch(
            "SELECT * FROM reconciliation_logs WHERE intent_id=$1 ORDER BY id DESC LIMIT $2", U(intent_id), limit)
        return [{"action": r["action"], "result": r["result"], "provider": r["provider"], "at": ep(r["at"])}
                for r in reversed(rows)]

    async def list_audit(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = await self.pool.fetch("SELECT * FROM audit_logs ORDER BY id DESC LIMIT $1", limit)
        return [{"actor": r["actor"], "action": r["action"], "target_type": r["target_type"],
                 "target_id": r["target_id"], "details": r["details"], "at": ep(r["at"])} for r in rows]

    async def add_system_event(self, level: str, source: str, message: str) -> None:
        await self.pool.execute("INSERT INTO system_events(level, source, message) VALUES ($1,$2,$3)",
                                level, source, message[:2000])

    async def list_system_events(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = await self.pool.fetch("SELECT * FROM system_events ORDER BY id DESC LIMIT $1", limit)
        return [{"level": r["level"], "source": r["source"], "message": r["message"], "at": ep(r["at"])} for r in rows]

    async def export_payments(self, since: float) -> list[dict[str, Any]]:
        rows = await self.pool.fetch("SELECT * FROM payment_intents WHERE created_at >= $1 ORDER BY created_at", dt(since))
        return [vars(_intent(r)) for r in rows]

    async def ping(self) -> float:
        t = time.perf_counter()
        await self.pool.fetchval("SELECT 1")
        return (time.perf_counter() - t) * 1000

    async def list_providers(self) -> list[ProviderRow]:
        rows = await self.pool.fetch("SELECT * FROM providers ORDER BY (role <> 'primary'), priority, id")
        return [_provider(r) for r in rows]

    async def get_provider(self, provider_id: int) -> ProviderRow | None:
        r = await self.pool.fetchrow("SELECT * FROM providers WHERE id=$1", provider_id)
        return _provider(r) if r else None

    async def add_provider(self, row: ProviderRow) -> ProviderRow:
        try:
            r = await self.pool.fetchrow(
                """INSERT INTO providers(name, kind, base_url, api_key_enc, api_key_hint, role, priority, enabled, rps)
                   VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9) RETURNING *""",
                row.name, row.kind, row.base_url, row.api_key_enc, row.api_key_hint, row.role, row.priority,
                row.enabled, row.rps)
        except asyncpg.UniqueViolationError as exc:
            raise DuplicateError("provider name") from exc
        return _provider(r)

    _PROVIDER_FIELDS = {"api_key_enc", "api_key_hint", "role", "priority", "enabled", "rps", "base_url"}

    async def update_provider(self, provider_id: int, **fields: Any) -> None:
        bad = set(fields) - self._PROVIDER_FIELDS
        if bad:
            raise ValueError(f"cannot update {bad}")
        if not fields:
            return
        cols = list(fields)
        sql = ", ".join(f"{c}=${i + 2}" for i, c in enumerate(cols))
        await self.pool.execute(f"UPDATE providers SET {sql}, updated_at=now() WHERE id=$1", provider_id,
                                *[fields[c] for c in cols])

    async def delete_provider(self, provider_id: int) -> None:
        await self.pool.execute("DELETE FROM providers WHERE id=$1", provider_id)

    async def provider_health(self, provider_id: int, ok: bool, error: str | None, rate_limited: bool) -> None:
        if ok:
            await self.pool.execute(
                """UPDATE providers SET total_requests=total_requests+1, last_success_at=now(), consecutive_failures=0
                   WHERE id=$1""", provider_id)
        else:
            await self.pool.execute(
                """UPDATE providers SET total_requests=total_requests+1, total_errors=total_errors+1,
                   consecutive_failures=consecutive_failures+1, last_error_at=now(), last_error=$2,
                   rate_limited=rate_limited + CASE WHEN $3 THEN 1 ELSE 0 END WHERE id=$1""",
                provider_id, (error or "")[:300], rate_limited)
