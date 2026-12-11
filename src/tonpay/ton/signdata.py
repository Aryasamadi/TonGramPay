"""Verification of TON Connect ``signData`` results from widget ``sign_data`` queries.

Signed message for text/binary payloads (docs.ton.org, "How to sign data with TON Connect"):
    0xFFFF || "ton-connect/sign-data/" || wc:int32be || addr_hash:32 || len(domain):uint32be ||
    domain || timestamp:uint64be || ("txt"|"bin") || len(data):uint32be || data
signature = Ed25519(sha256(message)).

For widgets Telegram sets ``domain`` to ``bot<BOT_ID>``. The public key must come from trusted
wallet data (the on-chain ``get_public_key`` getter after validating StateInit and account
code); a key echoed in the query is accepted only if it equals the trusted key.
"""
from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .address import Address, AddressError, parse_address


class SignDataError(ValueError):
    pass


@dataclass(frozen=True)
class SignDataResult:
    signature: bytes
    address: Address
    timestamp: int
    domain: str
    payload_type: str
    payload_text: str | None
    payload_bytes: bytes


def parse_sign_data(raw_json: str) -> SignDataResult:
    if not isinstance(raw_json, str) or len(raw_json) > 16384:
        raise SignDataError("sign_data must be a JSON string of bounded size")
    try:
        obj: Any = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise SignDataError("sign_data is not valid JSON") from exc
    if not isinstance(obj, dict):
        raise SignDataError("sign_data must be an object")
    try:
        sig = base64.b64decode(str(obj["signature"]), validate=True)
        addr, _ = parse_address(str(obj["address"]))
        ts = obj["timestamp"]
        domain = obj["domain"]
        payload = obj["payload"]
    except (KeyError, ValueError, AddressError) as exc:
        raise SignDataError(f"malformed sign_data: {exc}") from exc
    if not isinstance(ts, int) or isinstance(ts, bool) or ts <= 0:
        raise SignDataError("timestamp must be a positive integer")
    if not isinstance(domain, str) or not domain:
        raise SignDataError("domain missing")
    if len(sig) != 64:
        raise SignDataError("signature must be 64 bytes")
    if not isinstance(payload, dict) or payload.get("type") not in ("text", "binary"):
        raise SignDataError("only text and binary payloads are accepted")
    if payload["type"] == "text":
        text = payload.get("text")
        if not isinstance(text, str) or not text:
            raise SignDataError("text payload missing")
        data = text.encode("utf-8")
        ptext: str | None = text
    else:
        try:
            data = base64.b64decode(str(payload.get("bytes", "")), validate=True)
        except ValueError as exc:
            raise SignDataError("binary payload is not base64") from exc
        if not data:
            raise SignDataError("binary payload empty")
        ptext = None
    return SignDataResult(sig, addr, ts, domain, payload["type"], ptext, data)


def build_signed_message(res: SignDataResult) -> bytes:
    dom = res.domain.encode("utf-8")
    prefix = b"txt" if res.payload_type == "text" else b"bin"
    return b"".join([
        b"\xff\xff",
        b"ton-connect/sign-data/",
        res.address.workchain.to_bytes(4, "big", signed=True),
        res.address.hash,
        len(dom).to_bytes(4, "big"),
        dom,
        res.timestamp.to_bytes(8, "big"),
        prefix,
        len(res.payload_bytes).to_bytes(4, "big"),
        res.payload_bytes,
    ])


def verify_signature(res: SignDataResult, public_key: bytes) -> bool:
    if len(public_key) != 32:
        return False
    digest = hashlib.sha256(build_signed_message(res)).digest()
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(res.signature, digest)
        return True
    except (InvalidSignature, ValueError):
        return False


def check_context(
    res: SignDataResult,
    *,
    expected_domain: str,
    expected_text: str,
    wallet_address: str,
    now: int,
    max_age: int,
    not_before: int,
    future_skew: int = 60,
) -> None:
    """Checks that do not need the public key. Raises SignDataError on any mismatch."""
    if res.domain != expected_domain:
        raise SignDataError("domain mismatch")
    if res.payload_type != "text" or res.payload_text != expected_text:
        raise SignDataError("signed payload does not match the challenge")
    try:
        wa, _ = parse_address(wallet_address)
    except AddressError as exc:
        raise SignDataError("query wallet address malformed") from exc
    if wa != res.address:
        raise SignDataError("signed address differs from the query wallet")
    if res.timestamp > now + future_skew:
        raise SignDataError("timestamp is in the future")
    if now - res.timestamp > max_age:
        raise SignDataError("signature is too old")
    if res.timestamp < not_before:
        raise SignDataError("signature predates the challenge")
