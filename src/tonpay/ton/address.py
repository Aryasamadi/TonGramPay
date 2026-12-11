"""TON address parsing and formatting (raw and user-friendly forms).

User-friendly form: 36 bytes = tag(1) | workchain(1, signed) | hash(32) | crc16-xmodem(2),
encoded with base64 or base64url into 48 characters.
tag 0x11 = bounceable, 0x51 = non-bounceable, |0x80 = testnet-only.
"""
from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass

_TAG_BOUNCEABLE = 0x11
_TAG_NON_BOUNCEABLE = 0x51
_TAG_TESTNET = 0x80
_RAW_RE = re.compile(r"^(-?\d{1,3}):([0-9a-fA-F]{64})$")
_FRIENDLY_RE = re.compile(r"^[A-Za-z0-9_\-+/]{48}$")


class AddressError(ValueError):
    """Raised when an address string is malformed."""


def crc16_xmodem(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return crc


@dataclass(frozen=True)
class ParsedFlags:
    friendly: bool
    bounceable: bool | None
    testnet_only: bool | None
    url_safe: bool | None


@dataclass(frozen=True)
class Address:
    workchain: int
    hash: bytes

    def __post_init__(self) -> None:
        if len(self.hash) != 32:
            raise AddressError("address hash must be 32 bytes")
        if self.workchain not in (0, -1):
            raise AddressError("only workchains 0 and -1 are supported")

    @property
    def raw(self) -> str:
        return f"{self.workchain}:{self.hash.hex()}"

    def friendly(self, *, bounceable: bool = True, testnet: bool = False, url_safe: bool = True) -> str:
        tag = _TAG_BOUNCEABLE if bounceable else _TAG_NON_BOUNCEABLE
        if testnet:
            tag |= _TAG_TESTNET
        body = bytes([tag, self.workchain & 0xFF]) + self.hash
        full = body + crc16_xmodem(body).to_bytes(2, "big")
        enc = base64.urlsafe_b64encode(full) if url_safe else base64.b64encode(full)
        return enc.decode("ascii")

    def short(self) -> str:
        f = self.friendly()
        return f"{f[:6]}…{f[-6:]}"


def parse_address(value: str) -> tuple[Address, ParsedFlags]:
    """Parse a raw (``wc:hex``) or user-friendly address. Raises AddressError."""
    if not isinstance(value, str):
        raise AddressError("address must be a string")
    s = value.strip()
    m = _RAW_RE.match(s)
    if m:
        return Address(int(m.group(1)), bytes.fromhex(m.group(2))), ParsedFlags(False, None, None, None)
    if not _FRIENDLY_RE.match(s):
        raise AddressError("unrecognized address format")
    has_url = "-" in s or "_" in s
    has_std = "+" in s or "/" in s
    if has_url and has_std:
        raise AddressError("mixed base64 alphabets")
    try:
        data = base64.urlsafe_b64decode(s) if not has_std else base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise AddressError("invalid base64") from exc
    if len(data) != 36:
        raise AddressError("invalid address length")
    if crc16_xmodem(data[:34]) != int.from_bytes(data[34:], "big"):
        raise AddressError("address checksum mismatch")
    tag = data[0]
    testnet = bool(tag & _TAG_TESTNET)
    base_tag = tag & ~_TAG_TESTNET
    if base_tag not in (_TAG_BOUNCEABLE, _TAG_NON_BOUNCEABLE):
        raise AddressError("unknown address tag")
    wc = data[1] - 256 if data[1] > 127 else data[1]
    addr = Address(wc, data[2:34])
    return addr, ParsedFlags(True, base_tag == _TAG_BOUNCEABLE, testnet, not has_std)


def normalize_raw(value: str) -> str:
    """Return canonical raw form ``wc:lowercasehex`` for any accepted address string."""
    return parse_address(value)[0].raw


def try_normalize_raw(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return normalize_raw(value)
    except AddressError:
        return None


def same_address(a: str | None, b: str | None) -> bool:
    ra, rb = try_normalize_raw(a), try_normalize_raw(b)
    return ra is not None and ra == rb


def validate_user_address(value: str, *, allow_testnet: bool = False) -> Address:
    """Validate an address typed by a user for use on mainnet basechain."""
    addr, flags = parse_address(value)
    if flags.testnet_only and not allow_testnet:
        raise AddressError("testnet-only address is not allowed on mainnet")
    if addr.workchain != 0:
        raise AddressError("only basechain (workchain 0) wallets are supported")
    return addr


def friendly_of(raw: str) -> str:
    return parse_address(raw)[0].friendly(bounceable=True)
