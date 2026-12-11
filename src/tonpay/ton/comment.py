"""Plain-text transaction comments (op = 0 followed by UTF-8 "snake" data)."""
from __future__ import annotations

from .cell import Cell, CellBuilder, CellError, boc_from_base64, boc_to_base64

MAX_ROOT_COMMENT_BYTES = 123  # (1023 - 32) // 8


def build_comment_cell(text: str) -> Cell:
    data = text.encode("utf-8")
    if not data:
        raise ValueError("comment must not be empty")
    if len(data) > MAX_ROOT_COMMENT_BYTES:
        raise ValueError("comment too long for a single cell")
    return CellBuilder().store_uint(0, 32).store_bytes(data).end()


def build_comment_payload(text: str) -> str:
    """Base64 BoC of the comment message body, used as the widget ``payload``."""
    return boc_to_base64(build_comment_cell(text))


def parse_comment_cell(cell: Cell, *, max_depth: int = 16) -> str | None:
    """Return the text if the body is a plain-text comment, otherwise None."""
    try:
        r = cell.reader()
        if r.remaining_bits < 32 or r.read_uint(32) != 0:
            return None
        chunks = bytearray()
        cur = r
        depth = 0
        while True:
            if cur.remaining_bits % 8:
                return None
            chunks += cur.read_bytes(cur.remaining_bits // 8)
            if not cur.cell.refs:
                break
            depth += 1
            if depth > max_depth or len(cur.cell.refs) != 1:
                return None
            cur = cur.cell.refs[0].reader()
        return chunks.decode("utf-8")
    except (CellError, UnicodeDecodeError):
        return None


def parse_comment_boc(b64: str | None) -> str | None:
    if not b64:
        return None
    try:
        return parse_comment_cell(boc_from_base64(b64))
    except (CellError, ValueError):
        return None


def normalize_comment(text: str | None) -> str | None:
    if text is None:
        return None
    t = text.strip().upper()
    return t or None
