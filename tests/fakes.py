"""Deterministic fakes for tests. These are SIMULATIONS: no real blockchain or Telegram traffic."""
from __future__ import annotations

import base64
import hashlib
import itertools
import os
from dataclasses import replace
from typing import Any

from tonpay.config import Settings
from tonpay.ton.address import Address
from tonpay.ton.models import AccountState, ChainMsg, ChainTx
from tonpay.ton.providers.base import ProviderError

_counter = itertools.count(1)
FAKE_MC_SEQNO = 123456
FAKE_HEAD = FAKE_MC_SEQNO + 4  # simulated indexer head: committed blocks after the tx


def rand_addr(seed: str | None = None) -> Address:
    h = hashlib.sha256((seed or os.urandom(8).hex()).encode()).digest()
    return Address(0, h)


def h64(seed: str | None = None) -> str:
    return hashlib.sha256((seed or os.urandom(8).hex()).encode()).hexdigest()


def settings(**over: Any) -> Settings:
    base = dict(bot_token="123456789:" + "A" * 35, bot_id=123456789, database_url="postgresql://x",
                master_key=base64.b64encode(b"k" * 32).decode(), master_key_id="k1",
                admin_ids=frozenset({999}), mode="polling")
    base.update(over)
    return Settings(**base)  # type: ignore[arg-type]


class Clock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


def msg(*, src: str | None, dst: str, value: int | None, comment: str | None = None, bounced: bool = False,
        external: bool = False, hash_hex: str | None = None, norm: str | None = None) -> ChainMsg:
    return ChainMsg(hash_hex or h64(), norm, src, dst, value, True, bounced, comment, 0 if comment else None,
                    external)


def tx(*, account: str, in_msg: ChainMsg | None, out_msgs: tuple[ChainMsg, ...] = (), final: bool = True,
       aborted: bool = False, compute_success: bool = True, compute_skipped: bool = False,
       action_success: bool | None = True, bounce_phase: bool = False, utime: int = 1_800_000_000,
       lt: int | None = None, credit: int | None = 0, emulated: bool = False, provider: str = "fake",
       hash_hex: str | None = None, head: int | None = FAKE_HEAD) -> ChainTx:
    return ChainTx(provider, hash_hex or h64(), account, lt if lt is not None else next(_counter) * 1000, utime,
                   FAKE_MC_SEQNO if final else None, emulated, None, aborted, compute_success, compute_skipped,
                   action_success, bounce_phase, credit, in_msg, out_msgs, indexer_head_seqno=head)


class FakeChain:
    """Fake indexer. ``down`` simulates an outage; ``lag`` hides txs newer than ``visible_after``."""

    kind = "fake"
    reports_finality = True

    def __init__(self, name: str = "fake", clock: Any = None) -> None:
        self.name = name
        self.clock = clock
        self.head_seqno: int | None = None  # None: keep each tx's own simulated head
        self.head_lag = 0.0  # seconds the simulated indexer trails the clock
        self.head_down = False
        self.txs: list[ChainTx] = []
        self.down = False
        self.calls: list[str] = []
        self.public_keys: dict[str, bytes] = {}
        self.states: dict[str, AccountState] = {}

    def _chk(self, op: str) -> None:
        self.calls.append(op)
        if self.down:
            raise ProviderError("simulated outage")

    def add(self, *txs: ChainTx) -> None:
        self.txs.extend(txs)

    def _view(self, t: ChainTx) -> ChainTx:
        return t if self.head_seqno is None else replace(t, indexer_head_seqno=self.head_seqno)

    async def masterchain_head(self) -> tuple[int, int]:
        self._chk("head")
        if self.head_down:
            raise ProviderError("simulated head outage")
        utime = int(self.clock() - self.head_lag) if self.clock else 4_000_000_000
        return (self.head_seqno if self.head_seqno is not None else FAKE_HEAD), utime

    async def transactions_by_message(self, msg_hash_hex: str, direction: str) -> list[ChainTx]:
        self._chk("by_msg")
        return [self._view(t) for t in self.txs if t.in_msg and msg_hash_hex in (t.in_msg.hash_hex, t.in_msg.hash_norm_hex)]

    async def transaction_by_hash(self, tx_hash_hex: str) -> ChainTx | None:
        self._chk("by_hash")
        return next((self._view(t) for t in self.txs if t.hash_hex == tx_hash_hex), None)

    async def account_transactions(self, account_raw: str, after_lt: int, limit: int,
                                   start_utime: int | None = None) -> list[ChainTx]:
        self._chk("account_txs")
        out = sorted((t for t in self.txs if t.account_raw == account_raw and t.lt > after_lt
                      and (start_utime is None or after_lt > 0 or t.utime >= start_utime)), key=lambda t: t.lt)
        return [self._view(t) for t in out[:limit]]

    async def account_state(self, account_raw: str) -> AccountState:
        self._chk("state")
        return self.states.get(account_raw, AccountState("nonexist", None, None))

    async def get_public_key(self, account_raw: str) -> bytes:
        self._chk("pubkey")
        if account_raw not in self.public_keys:
            raise ProviderError("no key", retryable=False)
        return self.public_keys[account_raw]

    async def aclose(self) -> None:
        return None


def widget_payment(chain: FakeChain, *, sender: str, recipient: str, value: int, comment: str | None,
                   msg_hash: str | None = None, recipient_ok: bool = True, bounce: bool = False,
                   sender_ok: bool = True, final: bool = True, to_other: str | None = None,
                   utime: int = 1_800_000_000) -> tuple[str, ChainTx, ChainTx | None]:
    """Create the sender tx (external-in with msg_hash) and the recipient tx it produced."""
    mh = msg_hash or h64()
    dest = to_other or recipient
    out = msg(src=sender, dst=dest, value=value, comment=comment)
    stx = tx(account=sender, in_msg=msg(src=None, dst=sender, value=None, external=True, hash_hex=h64(), norm=mh),
             out_msgs=(out,) if sender_ok else (), aborted=not sender_ok, compute_success=sender_ok,
             final=final, utime=utime)
    rtx = None
    if sender_ok:
        bounce_out = (msg(src=dest, dst=sender, value=value - 1000, bounced=True),) if bounce else ()
        rtx = tx(account=dest, in_msg=ChainMsg(out.hash_hex, None, sender, dest, value, True, False, comment, 0,
                                               False),
                 out_msgs=bounce_out, bounce_phase=bounce, compute_success=recipient_ok and not bounce,
                 aborted=bounce, final=final, utime=utime + 1)
    chain.add(stx)
    if rtx:
        chain.add(rtx)
    return mh, stx, rtx
