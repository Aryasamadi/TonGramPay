"""Unguessable identifiers. Crockford base32 (no I, L, O, U) avoids look-alike characters."""
from __future__ import annotations

import re
import secrets

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
TRACKING_RE = re.compile(r"^TP[0-9A-HJKMNP-TV-Z]{10}$")
LINK_RE = re.compile(r"^PAY_[0-9A-HJKMNP-TV-Z]{16}$")
CHALLENGE_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{16}$")


def _rand(n: int) -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(n))


def new_tracking_code() -> str:
    """'TP' + 50 random bits. Also used verbatim as the on-chain comment (invoice payload)."""
    return "TP" + _rand(10)


def new_link_code() -> str:
    return "PAY_" + _rand(16)


def new_challenge_id() -> str:
    return _rand(16)
