"""Authenticated encryption for secrets at rest (API tokens) with AES-256-GCM.

The master key never touches the database: it is read from the MASTER_KEY environment
variable (32 random bytes, base64). Each ciphertext is bound to a context string (AAD), so a
ciphertext copied to another row/provider will not decrypt.
Stored format: b"v1" | key_id_len(1) | key_id | nonce(12) | ciphertext+tag
"""
from __future__ import annotations

import base64
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class CryptoError(Exception):
    pass


def generate_master_key() -> str:
    return base64.b64encode(os.urandom(32)).decode("ascii")


def _load_key(b64: str) -> bytes:
    try:
        key = base64.b64decode(b64.strip(), validate=True)
    except ValueError as exc:
        raise CryptoError("MASTER_KEY is not valid base64") from exc
    if len(key) != 32:
        raise CryptoError("MASTER_KEY must decode to exactly 32 bytes")
    return key


class SecretBox:
    def __init__(self, master_key_b64: str, key_id: str = "k1",
                 old_keys: dict[str, str] | None = None) -> None:
        if not key_id or len(key_id) > 32 or not key_id.isascii():
            raise CryptoError("invalid key id")
        self.key_id = key_id
        self._keys = {key_id: AESGCM(_load_key(master_key_b64))}
        for kid, k in (old_keys or {}).items():
            self._keys[kid] = AESGCM(_load_key(k))

    def encrypt(self, plaintext: str, context: str) -> bytes:
        nonce = os.urandom(12)
        kid = self.key_id.encode("ascii")
        ct = self._keys[self.key_id].encrypt(nonce, plaintext.encode("utf-8"), context.encode("utf-8"))
        return b"v1" + bytes([len(kid)]) + kid + nonce + ct

    def decrypt(self, blob: bytes, context: str) -> str:
        if not blob or blob[:2] != b"v1":
            raise CryptoError("unknown ciphertext version")
        n = blob[2]
        kid = blob[3:3 + n].decode("ascii")
        nonce = blob[3 + n:15 + n]
        ct = blob[15 + n:]
        aes = self._keys.get(kid)
        if aes is None:
            raise CryptoError(f"no key loaded for key id {kid!r}")
        try:
            return aes.decrypt(nonce, ct, context.encode("utf-8")).decode("utf-8")
        except InvalidTag as exc:
            raise CryptoError("ciphertext authentication failed") from exc

    def key_id_of(self, blob: bytes) -> str:
        n = blob[2]
        return blob[3:3 + n].decode("ascii")


def mask_secret(value: str | None) -> str:
    if not value:
        return "—"
    tail = value[-4:] if len(value) >= 12 else ""
    return f"••••{tail}" if tail else "••••"
