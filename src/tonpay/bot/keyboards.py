"""Inline keyboard helpers. Button labels are short noun phrases; one action per button."""
from __future__ import annotations

from typing import Any

PAGE_SIZE = 6


def btn(text: str, data: str | None = None, url: str | None = None) -> dict[str, Any]:
    if url:
        return {"text": text, "url": url}
    if data is None or not 1 <= len(data.encode()) <= 64:
        raise ValueError(f"callback_data must be 1-64 bytes: {data!r}")
    return {"text": text, "callback_data": data}


def kb(*rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {"inline_keyboard": [r for r in rows if r]}


def back(data: str = "m:home", text: str = "‹ بازگشت") -> list[dict[str, Any]]:
    return [btn(text, data)]


def pager(prefix: str, page: int, pages: int) -> list[dict[str, Any]]:
    """Prev / position / next row; empty when everything fits on one page."""
    if pages <= 1:
        return []
    row = []
    row.append(btn("‹ قبلی", f"{prefix}:{page - 1}") if page > 0 else btn("·", "m:noop"))
    row.append(btn(f"{page + 1} / {pages}", "m:noop"))
    row.append(btn("بعدی ›", f"{prefix}:{page + 1}") if page + 1 < pages else btn("·", "m:noop"))
    return row


def paginate(items: list[Any], page: int) -> tuple[list[Any], int, int]:
    pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(0, page), pages - 1)
    return items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE], page, pages


HOME_ROWS = [
    [btn("👛 کیف پول‌های من", "w:list"), btn("🔗 لینک‌های دریافت", "l:list")],
    [btn("🧾 تاریخچهٔ پرداخت‌ها", "pm:list"), btn("👤 پروفایل من", "u:me")],
]
MAIN = kb(*HOME_ROWS)
