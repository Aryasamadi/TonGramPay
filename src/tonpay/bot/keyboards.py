"""Inline keyboard helpers."""
from __future__ import annotations

from typing import Any


def btn(text: str, data: str | None = None, url: str | None = None) -> dict[str, Any]:
    if url:
        return {"text": text, "url": url}
    if data is None or not 1 <= len(data.encode()) <= 64:
        raise ValueError(f"callback_data must be 1-64 bytes: {data!r}")
    return {"text": text, "callback_data": data}


def kb(*rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {"inline_keyboard": [r for r in rows if r]}


MAIN = kb([btn("👛 کیف پول‌ها", "w:list"), btn("🔗 لینک‌های پرداخت", "l:list")],
          [btn("🧾 پرداخت‌های من", "pm:list"), btn("❓ راهنما", "m:help")])
