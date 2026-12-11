"""Log redaction: removes bot tokens, API keys and registered secret values."""
from __future__ import annotations

import logging
import re
import threading

_BOT_TOKEN_RE = re.compile(r"(?<![0-9])\d{5,12}:[A-Za-z0-9_-]{30,}")
_BEARER_RE = re.compile(r"(?i)(authorization|x-api-key|api[_-]?key|token)([\"'=:\s]+)([A-Za-z0-9._\-]{8,})")
_lock = threading.Lock()
_secrets: set[str] = set()


def register_secret(value: str | None) -> None:
    if value and len(value) >= 6:
        with _lock:
            _secrets.add(value)


def redact(text: str) -> str:
    if not text:
        return text
    out = _BOT_TOKEN_RE.sub("[REDACTED_BOT_TOKEN]", text)
    out = _BEARER_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", out)
    with _lock:
        secrets = sorted(_secrets, key=len, reverse=True)
    for s in secrets:
        if s in out:
            out = out.replace(s, "[REDACTED]")
    return out


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001 - never break logging
            msg = str(record.msg)
        record.msg = redact(msg)
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        return True
