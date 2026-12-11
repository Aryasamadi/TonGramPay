"""Read-only live checks used by the manual GitHub workflows (no database, never sends funds).

* ``provider-smoke``: pings each configured provider and parses the latest transactions of an account.
* ``verify-tx``: re-runs the exact production verification rules for a real widget payment given its
  msg_hash (from sent_transaction), the sending wallet, recipient, amount and comment.
"""
from __future__ import annotations

import json
import os
from typing import Any

from ..payments.engine import PaymentEngine
from ..payments.verifier import Expected, evaluate_incoming, evaluate_sender
from ..ton.address import parse_address, same_address
from ..ton.models import configure_finality
from ..ton.providers.base import ProviderHandle, ProviderPool
from ..ton.providers.tonapi import TonApiV2
from ..ton.providers.toncenter import ToncenterV3


def _pool() -> ProviderPool:
    # Same finality policy as production (see .env.example); smoke output shows finality_int for calibration.
    fin = (os.environ.get("TONCENTER_FINALIZED_VALUE") or "").strip()
    configure_finality(int(os.environ.get("FINALITY_MC_MARGIN") or 1), int(fin) if fin else None)
    handles = [ProviderHandle(ToncenterV3("toncenter", os.environ.get("TONCENTER_BASE_URL", "https://toncenter.com"),
                                          os.environ.get("TONCENTER_API_KEY") or None),
                              rps=5 if os.environ.get("TONCENTER_API_KEY") else 0.9, role="primary")]
    if os.environ.get("TONAPI_API_KEY"):
        handles.append(ProviderHandle(TonApiV2("tonapi", os.environ.get("TONAPI_BASE_URL", "https://tonapi.io"),
                                               os.environ["TONAPI_API_KEY"]), rps=0.9, role="fallback"))
    return ProviderPool(handles)


async def provider_smoke(account: str) -> dict[str, Any]:
    pool = _pool()
    out: dict[str, Any] = {"providers": {}}
    try:
        for h in pool.handles:
            try:
                out["providers"][h.name] = {"ping": await h.provider.ping()}
            except Exception as exc:  # noqa: BLE001
                out["providers"][h.name] = {"error": str(exc)}
        raw = parse_address(account)[0].raw
        txs, used = await pool.call("account_transactions", raw, 0, 5, None, finality_capable=True)
        out["account"] = raw
        out["parsed"] = [t.summary() for t in txs[-5:]]
        out["all_final"] = all(t.is_final() for t in txs)
        out["provider_used"] = used
    finally:
        await pool.aclose()
    return out


async def verify_tx(*, msg_hash: str, wallet: str, recipient: str, amount_nano: int, comment: str) -> dict[str, Any]:
    pool = _pool()
    try:
        wallet_raw = parse_address(wallet)[0].raw
        recipient_raw = parse_address(recipient)[0].raw
        sender_txs, p1 = await pool.call("transactions_by_message", msg_hash.lower(), "in", finality_capable=True)
        stx = PaymentEngine._pick_sender(sender_txs, msg_hash.lower())
        if stx is None:
            return {"result": "not_found", "detail": "no sender transaction for this msg_hash (yet)"}
        sc = evaluate_sender(stx, wallet_raw=wallet_raw, msg_hash_hex=msg_hash.lower(), recipient_raw=recipient_raw)
        res: dict[str, Any] = {"sender_tx": stx.summary(), "sender_check": {"ok": sc.ok, "outcome": sc.outcome.value,
                                                                           "reason": sc.reason}, "provider": p1}
        if not sc.ok or sc.out_msg is None or sc.out_msg.hash_hex is None:
            res["result"] = sc.outcome.value
            return res
        rtxs, _ = await pool.call("transactions_by_message", sc.out_msg.hash_hex, "in", finality_capable=True)
        rtx = next((t for t in rtxs if same_address(t.account_raw, recipient_raw)), None)
        if rtx is None:
            res["result"] = "recipient_tx_not_found"
            return res
        v = evaluate_incoming(rtx, Expected(recipient_raw, amount_nano, comment, wallet_raw))
        res.update({"recipient_tx": rtx.summary(), "result": v.outcome.value, "reason": v.reason,
                    "msg_hash": msg_hash.lower(), "tx_hash": rtx.hash_hex,
                    "note": "msg_hash identifies the external message; tx_hash is the recipient transaction"})
        return res
    finally:
        await pool.aclose()


def dump(obj: Any) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False, default=str)
