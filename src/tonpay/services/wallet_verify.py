"""Wallet-control verification with widget signData and single-use challenges."""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Callable

from ..config import Settings
from ..payments.codes import CHALLENGE_RE, new_challenge_id
from ..store.base import Store
from ..store.models import Challenge, Wallet
from ..ton.address import AddressError, parse_address
from ..ton.providers.base import AllProvidersFailed, ProviderPool
from ..ton.signdata import SignDataError, check_context, parse_sign_data, verify_signature
from ..ton.stateinit import state_init_matches

log = logging.getLogger(__name__)


class KeyResolutionError(Exception):
    pass


@dataclass
class VerifyOutcome:
    ok: bool
    message: str
    wallet: Wallet | None = None


def challenge_text(user_id: int, cid: str, issued: float, bot_username: str | None) -> str:
    when = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(issued))
    who = f"@{bot_username}" if bot_username else "this bot"
    return (f"TonPay wallet ownership check for {who}\nTelegram ID: {user_id}\nChallenge: {cid}\n"
            f"Issued: {when}\nSigning this message does not transfer any funds.")


async def resolve_public_key(pool: ProviderPool, address_raw: str, state_init_b64: str | None) -> bytes:
    """Trusted key: StateInit must derive to the address, account must be active with the same code,
    and the key is read from the on-chain get_public_key getter (works for WalletTg key rotation)."""
    if not state_init_b64:
        raise KeyResolutionError("wallet StateInit missing in the query; key cannot be established")
    addr = parse_address(address_raw)[0]
    try:
        info = state_init_matches(addr, state_init_b64)
    except ValueError as exc:
        raise KeyResolutionError(str(exc)) from exc
    try:
        state, _ = await pool.call("account_state", addr.raw, finality_capable=True)
    except AllProvidersFailed as exc:
        raise KeyResolutionError(f"blockchain provider unavailable: {exc}") from exc
    if state.status != "active":
        raise KeyResolutionError("wallet is not deployed on-chain yet (send one outgoing transfer first)")
    if not state.code_hash_hex or info.code_hash is None or state.code_hash_hex != info.code_hash.hex():
        raise KeyResolutionError("active wallet code differs from its StateInit code")
    try:
        key, _ = await pool.call("get_public_key", addr.raw, finality_capable=True)
    except AllProvidersFailed as exc:
        raise KeyResolutionError(f"get_public_key failed: {exc}") from exc
    return key


class WalletVerifier:
    def __init__(self, store: Store, pool: ProviderPool, settings: Settings,
                 clock: Callable[[], float] = time.time, bot_username: str | None = None) -> None:
        self.store = store
        self.pool = pool
        self.s = settings
        self.clock = clock
        self.bot_username = bot_username

    async def new_challenge(self, user_id: int) -> Challenge:
        now = self.clock()
        cid = new_challenge_id()
        ch = Challenge(cid, user_id, "wallet_verify", challenge_text(user_id, cid, now, self.bot_username),
                       self.s.network_id, now, now + self.s.challenge_ttl_seconds)
        return await self.store.create_challenge(ch)

    @staticmethod
    def chat_data(ch: Challenge, state: str = "open", error: str | None = None) -> str:
        d = {"c": ch.id, "t": ch.payload_text, "s": state}
        if error:
            d["e"] = error[:120]
        return json.dumps(d, ensure_ascii=False, separators=(",", ":"))

    async def verify(self, *, from_id: int, data: str, sign_data_json: str, wallet_address: str,
                     state_init: str | None, public_key_hex: str | None) -> VerifyOutcome:
        if not data.startswith("v:") or not CHALLENGE_RE.match(data[2:]):
            return VerifyOutcome(False, "درخواست نامعتبر")
        cid = data[2:]
        ch = await self.store.get_challenge(cid)
        now = self.clock()
        if ch is None or ch.user_id != from_id:
            return VerifyOutcome(False, "چالش یافت نشد")
        if ch.used_at is not None:
            return VerifyOutcome(False, "این چالش قبلاً استفاده شده است")
        if ch.expires_at <= now:
            await self.store.fail_challenge(cid, "expired")
            return VerifyOutcome(False, "مهلت چالش تمام شده است")
        try:
            res = parse_sign_data(sign_data_json)
            check_context(res, expected_domain=self.s.sign_domain, expected_text=ch.payload_text,
                          wallet_address=wallet_address, now=int(now), max_age=self.s.sign_max_age_seconds,
                          not_before=int(ch.created_at) - 60)
            if res.address.workchain != 0:
                raise SignDataError("only basechain wallets are supported")
            key = await resolve_public_key(self.pool, res.address.raw, state_init)
            if public_key_hex and public_key_hex.lower() != key.hex():
                raise SignDataError("public key in the query differs from the on-chain key")
            if not verify_signature(res, key):
                raise SignDataError("invalid signature")
        except (SignDataError, KeyResolutionError, AddressError) as exc:
            await self.store.fail_challenge(cid, str(exc))
            await self.store.audit(from_id, "wallet.verify_failed", "challenge", cid, {"reason": str(exc)})
            return VerifyOutcome(False, f"تأیید ناموفق: {exc}")
        wallet = await self.store.consume_challenge_verify_wallet(
            cid, from_id, now, res.address.raw, res.address.friendly(bounceable=False), key.hex())
        if wallet is None:
            return VerifyOutcome(False, "این چالش قبلاً استفاده شده یا منقضی شده است")
        await self.store.audit(from_id, "wallet.verified", "wallet", str(wallet.id), {"address": wallet.address_raw})
        return VerifyOutcome(True, "کیف پول با امضای معتبر تأیید شد", wallet)
