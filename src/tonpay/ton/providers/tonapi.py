"""TonAPI v2 adapter (secondary provider).

TonAPI's transaction schema does not expose a masterchain block seqno, so this adapter sets
``reports_finality = False``: it can locate transactions and act as an independent cross-check
(CONFIRMATION_QUORUM=2) but it can never be the sole source of a confirmation.
Status: EXPERIMENTAL until the provider integration workflow passes against mainnet.
"""
from __future__ import annotations

from typing import Any

import httpx

from ..address import try_normalize_raw
from ..models import AccountState, ChainMsg, ChainTx, hash_to_hex
from .base import ProviderError
from .http import request_json


def _acct(v: Any) -> str | None:
    if isinstance(v, dict):
        v = v.get("address")
    return try_normalize_raw(v) if isinstance(v, str) else None


def _int(v: Any) -> int | None:
    try:
        return None if v is None or isinstance(v, bool) else int(v)
    except (TypeError, ValueError):
        return None


def _msg(m: Any) -> ChainMsg | None:
    if not isinstance(m, dict):
        return None
    body = m.get("decoded_body") if isinstance(m.get("decoded_body"), dict) else {}
    comment = body.get("text") if m.get("decoded_op_name") == "text_comment" else None
    return ChainMsg(
        hash_hex=hash_to_hex(m.get("hash")), hash_norm_hex=hash_to_hex(m.get("hash_norm")),
        source_raw=_acct(m.get("source")), destination_raw=_acct(m.get("destination")),
        value_nano=_int(m.get("value")), bounce=m.get("bounce") if isinstance(m.get("bounce"), bool) else None,
        bounced=m.get("bounced") if isinstance(m.get("bounced"), bool) else None,
        comment=comment if isinstance(comment, str) else None, opcode=None,
        is_external_in=m.get("msg_type") == "ext_in_msg")


def parse_tonapi_tx(t: Any, provider: str) -> ChainTx | None:
    if not isinstance(t, dict):
        return None
    h, acct, lt = hash_to_hex(t.get("hash")), _acct(t.get("account")), _int(t.get("lt"))
    if not h or not acct or lt is None:
        return None
    cp = t.get("compute_phase") if isinstance(t.get("compute_phase"), dict) else None
    ap = t.get("action_phase") if isinstance(t.get("action_phase"), dict) else None
    cr = t.get("credit_phase") if isinstance(t.get("credit_phase"), dict) else None
    return ChainTx(
        provider=provider, hash_hex=h, account_raw=acct, lt=lt, utime=_int(t.get("utime")) or 0,
        mc_block_seqno=None, emulated=False, finality=None,
        aborted=t.get("aborted") if isinstance(t.get("aborted"), bool) else None,
        compute_success=cp.get("success") if cp and isinstance(cp.get("success"), bool) else None,
        compute_skipped=cp.get("skipped") if cp and isinstance(cp.get("skipped"), bool) else None,
        action_success=ap.get("success") if ap and isinstance(ap.get("success"), bool) else None,
        has_bounce_phase=isinstance(t.get("bounce_phase"), (dict, str)),
        credit_nano=_int(cr.get("credit")) if cr else None,
        in_msg=_msg(t.get("in_msg")),
        out_msgs=tuple(x for x in (_msg(o) for o in (t.get("out_msgs") or [])) if x))


class TonApiV2:
    kind = "tonapi_v2"
    reports_finality = False

    def __init__(self, name: str, base_url: str, api_key: str | None, *, timeout: float = 15.0,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.name = name
        self.base = base_url.rstrip("/")
        headers = {"Accept": "application/json", "User-Agent": "tonpay-bot/1.0"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self._client = httpx.AsyncClient(timeout=timeout, headers=headers, transport=transport)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def transactions_by_message(self, msg_hash_hex: str, direction: str) -> list[ChainTx]:
        if direction != "in":
            return []
        data = await request_json(self._client, "GET",
                                  f"{self.base}/v2/blockchain/messages/{msg_hash_hex}/transaction",
                                  not_found_ok=True)
        tx = parse_tonapi_tx(data, self.name) if data else None
        return [tx] if tx else []

    async def transaction_by_hash(self, tx_hash_hex: str) -> ChainTx | None:
        data = await request_json(self._client, "GET", f"{self.base}/v2/blockchain/transactions/{tx_hash_hex}",
                                  not_found_ok=True)
        return parse_tonapi_tx(data, self.name) if data else None

    async def account_transactions(self, account_raw: str, after_lt: int, limit: int,
                                   start_utime: int | None = None) -> list[ChainTx]:
        data = await request_json(self._client, "GET",
                                  f"{self.base}/v2/blockchain/accounts/{account_raw}/transactions",
                                  params={"after_lt": after_lt, "limit": limit, "sort_order": "asc"})
        if not isinstance(data, dict) or not isinstance(data.get("transactions"), list):
            raise ProviderError("unexpected response shape (transactions)")
        txs = [x for x in (parse_tonapi_tx(t, self.name) for t in data["transactions"]) if x]
        return sorted((t for t in txs if t.lt > after_lt), key=lambda t: t.lt)

    async def account_state(self, account_raw: str) -> AccountState:
        raise ProviderError("account_state is not used from TonAPI (finality/code checks require Toncenter)",
                            retryable=False)

    async def get_public_key(self, account_raw: str) -> bytes:
        raise ProviderError("get_public_key is not used from TonAPI", retryable=False)

    async def ping(self) -> str:
        data = await request_json(self._client, "GET", f"{self.base}/v2/status")
        if not isinstance(data, dict):
            raise ProviderError("unexpected status response")
        return "ok, rest_online=" + str(data.get("rest_online"))
