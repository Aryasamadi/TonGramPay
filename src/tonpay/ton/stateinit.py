"""StateInit parsing: address derivation check and code hash extraction."""
from __future__ import annotations

from dataclasses import dataclass

from .address import Address
from .cell import Cell, CellError, boc_from_base64


@dataclass(frozen=True)
class StateInitInfo:
    hash: bytes
    code: Cell | None
    data: Cell | None

    @property
    def code_hash(self) -> bytes | None:
        return self.code.hash() if self.code is not None else None


def parse_state_init(b64: str) -> StateInitInfo:
    root = boc_from_base64(b64)
    r = root.reader()
    if r.read_bit():  # fixed_prefix_length / split_depth
        r.read_uint(5)
    if r.read_bit():  # special: tick/tock
        r.read_uint(2)
    code = r.read_ref() if r.read_bit() else None
    data = r.read_ref() if r.read_bit() else None
    if r.read_bit():  # library dictionary present
        r.read_ref()
    if r.remaining_bits != 0:
        raise CellError("unexpected trailing bits in StateInit")
    return StateInitInfo(root.hash(), code, data)


def state_init_matches(address: Address, state_init_b64: str) -> StateInitInfo:
    """Raise ValueError unless the StateInit derives exactly to ``address``."""
    info = parse_state_init(state_init_b64)
    if info.hash != address.hash:
        raise ValueError("StateInit does not derive to the wallet address")
    if info.code is None:
        raise ValueError("StateInit has no code")
    return info
