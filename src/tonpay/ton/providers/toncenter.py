"""Toncenter API v3 adapter (indexer). Field mapping follows docs.ton.org/api/v3 schemas.

Every parse is defensive: a missing field becomes None, and the verifier treats None as
"insufficient data", which never confirms a payment.
"""
from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from ..address import try_normalize_raw
from ..cell import CellError, boc_from_base64
from ..comment import parse_comment_boc
from ..models import AccountState, ChainMsg, ChainTx, hash_to_hex
from .base import ProviderError
from .http import request_json

log = logging.getLogger(__name__)
HEAD_CACHE_SECONDS = 1.0


def _int(v: Any) -> int | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        return int(str(v), 0) if isinstance(v, str) and v.startswith("0x") else int(v)
    except (TypeError, ValueError):
        return None


def _bool(v: Any) -> bool | None:
    return v if isinstance(v, bool) else None


def parse_message(m: dict[str, Any] | None) -> ChainMsg | None:
    if not isinstance(m, dict):
        return None
    content = m.get("message_content") if isinstance(m.get("message_content"), dict) else {}
    body = content.get("body") if isinstance(content, dict) else None
    comment = parse_comment_boc(body) if isinstance(body, str) else None
    source = m.get("source")
    is_ext = source in (None, "") and m.get("value") in (None, "")
    return ChainMsg(
        hash_hex=hash_to_hex(m.get("hash")),
        hash_norm_hex=hash_to_hex(m.get("hash_norm")),
        source_raw=try_normalize_raw(source) if isinstance(source, str) else None,
        destination_raw=try_normalize_raw(m.get("destination")) if isinstance(m.get("destination"), str) else None,
        value_nano=_int(m.get("value")),
        bounce=_bool(m.get("bounce")),
        bounced=_bool(m.get("bounced")),
        comment=comment,
        opcode=_int(m.get("opcode")),
        is_external_in=is_ext,
    )


def parse_transaction(t: dict[str, Any], provider: str = "toncenter", head_seqno: int | None = None) -> ChainTx | None:
    if not isinstance(t, dict):
        return None
    h = hash_to_hex(t.get("hash"))
    acct = try_normalize_raw(t.get("account")) if isinstance(t.get("account"), str) else None
    lt = _int(t.get("lt"))
    if not h or not acct or lt is None:
        return None
    d = t.get("description") if isinstance(t.get("description"), dict) else {}
    compute = d.get("compute_ph") if isinstance(d.get("compute_ph"), dict) else None
    action = d.get("action") if isinstance(d.get("action"), dict) else None
    credit = d.get("credit_ph") if isinstance(d.get("credit_ph"), dict) else None
    fin = t.get("finality")
    outs = tuple(x for x in (parse_message(o) for o in (t.get("out_msgs") or [])) if x is not None)
    return ChainTx(
        provider=provider,
        hash_hex=h,
        account_raw=acct,
        lt=lt,
        utime=_int(t.get("now")) or 0,
        mc_block_seqno=_int(t.get("mc_block_seqno")),
        emulated=bool(t.get("emulated")),
        finality=fin if isinstance(fin, str) else None,
        aborted=_bool(d.get("aborted")),
        compute_success=_bool(compute.get("success")) if compute else None,
        compute_skipped=_bool(compute.get("skipped")) if compute else None,
        action_success=_bool(action.get("success")) if action else None,
        has_bounce_phase=isinstance(d.get("bounce"), dict),
        credit_nano=_int(credit.get("credit")) if credit else None,
        in_msg=parse_message(t.get("in_msg")),
        out_msgs=outs,
        finality_int=fin if isinstance(fin, int) and not isinstance(fin, bool) else None,
        indexer_head_seqno=head_seqno,
    )


class ToncenterV3:
    kind = "toncenter_v3"
    reports_finality = True

    def __init__(self, name: str, base_url: str, api_key: str | None, *, timeout: float = 15.0,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.name = name
        self.base = base_url.rstrip("/")
        headers = {"Accept": "application/json", "User-Agent": "tonpay-bot/1.0"}
        if api_key:
            headers["X-API-Key"] = api_key
        self._client = httpx.AsyncClient(timeout=timeout, headers=headers, transport=transport)
        self._head: tuple[int, int] | None = None
        self._head_at = 0.0

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _get(self, path: str, params: Any) -> Any:
        return await request_json(self._client, "GET", f"{self.base}{path}", params=params)

    async def masterchain_head(self) -> tuple[int, int]:
        """(seqno, gen_utime) of the last masterchain block this indexer has committed (/api/v3/masterchainInfo)."""
        data = await self._get("/api/v3/masterchainInfo", None)
        last = data.get("last") if isinstance(data, dict) else None
        seq = _int(last.get("seqno")) if isinstance(last, dict) else None
        utime = _int(last.get("gen_utime")) if isinstance(last, dict) else None
        if seq is None or seq <= 0 or utime is None or utime <= 0:
            raise ProviderError("unexpected masterchainInfo response", retryable=True)
        self._head, self._head_at = (seq, utime), time.monotonic()
        return seq, utime

    async def _head_seqno(self) -> int | None:
        """Head read *before* the data query (or cached <=1 s), so it can only under-state finality."""
        if self._head is not None and time.monotonic() - self._head_at <= HEAD_CACHE_SECONDS:
            return self._head[0]
        try:
            return (await self.masterchain_head())[0]
        except ProviderError as exc:
            log.warning("masterchain head unavailable; transactions treated as not final: %s", exc)
            return None

    def _txs(self, data: Any, head: int | None) -> list[ChainTx]:
        if not isinstance(data, dict) or not isinstance(data.get("transactions"), list):
            raise ProviderError("unexpected response shape (transactions)", retryable=True)
        return [x for x in (parse_transaction(t, self.name, head) for t in data["transactions"]) if x]

    async def transactions_by_message(self, msg_hash_hex: str, direction: str) -> list[ChainTx]:
        head = await self._head_seqno()
        data = await self._get("/api/v3/transactionsByMessage",
                               {"msg_hash": msg_hash_hex, "direction": direction, "limit": 16})
        return self._txs(data, head)

    async def transaction_by_hash(self, tx_hash_hex: str) -> ChainTx | None:
        head = await self._head_seqno()
        data = await self._get("/api/v3/transactions", {"hash": tx_hash_hex, "limit": 1})
        txs = self._txs(data, head)
        return next((t for t in txs if t.hash_hex == tx_hash_hex.lower()), None)

    async def account_transactions(self, account_raw: str, after_lt: int, limit: int,
                                   start_utime: int | None = None) -> list[ChainTx]:
        params: dict[str, Any] = {"account": account_raw, "sort": "asc", "limit": limit}
        if after_lt > 0:
            params["start_lt"] = after_lt + 1
        elif start_utime:
            params["start_utime"] = start_utime
        head = await self._head_seqno()
        data = await self._get("/api/v3/transactions", params)
        return [t for t in self._txs(data, head) if t.lt > after_lt]

    async def account_state(self, account_raw: str) -> AccountState:
        data = await self._get("/api/v3/account", {"address": account_raw})
        if not isinstance(data, dict):
            raise ProviderError("unexpected response shape (account)")
        status = data.get("status")
        code = data.get("code") if isinstance(data.get("code"), str) else None
        code_hash = None
        if code:
            try:
                code_hash = boc_from_base64(code).hash().hex()
            except (CellError, ValueError):
                code_hash = None
        if not isinstance(status, str):
            raise ProviderError("account status missing in response")
        return AccountState(status=status, code_boc=code, code_hash_hex=code_hash)

    async def get_public_key(self, account_raw: str) -> bytes:
        data = await request_json(self._client, "POST", f"{self.base}/api/v3/runGetMethod",
                                  json_body={"address": account_raw, "method": "get_public_key", "stack": []})
        if not isinstance(data, dict) or data.get("exit_code") not in (0, 1):
            raise ProviderError("get_public_key failed", retryable=False)
        stack = data.get("stack") or []
        if not stack or not isinstance(stack[0], dict) or stack[0].get("type") != "num":
            raise ProviderError("get_public_key returned unexpected stack", retryable=False)
        value = _int(stack[0].get("value"))
        if value is None or value < 0 or value >= 1 << 256:
            raise ProviderError("get_public_key value out of range", retryable=False)
        return value.to_bytes(32, "big")

    async def ping(self) -> str:
        seq, utime = await self.masterchain_head()
        return f"ok, masterchain seqno {seq}, indexer lag {max(0, int(time.time()) - utime)}s"
