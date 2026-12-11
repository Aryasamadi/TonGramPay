"""Amount parsing/formatting. 1 TON = 10^9 nanoton. Floats are never used for money."""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

NANO = 10 ** 9
_AMOUNT_RE = re.compile(r"^\d{1,12}([.]\d{1,9})?$")
_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩٫,", "01234567890123456789..")


class AmountError(ValueError):
    pass


def parse_ton_amount(text: str) -> int:
    """Parse a user-typed TON amount (Latin or Persian digits) into nanoton."""
    s = text.strip().translate(_DIGITS).replace(" ", "")
    if not _AMOUNT_RE.match(s):
        raise AmountError("invalid amount format")
    try:
        value = Decimal(s)
    except InvalidOperation as exc:
        raise AmountError("invalid amount") from exc
    nano = value * NANO
    if nano != nano.to_integral_value():
        raise AmountError("too many decimal places")
    result = int(nano)
    if result <= 0:
        raise AmountError("amount must be positive")
    return result


def format_ton(nano: int) -> str:
    sign = "-" if nano < 0 else ""
    n = abs(int(nano))
    whole, frac = divmod(n, NANO)
    if frac == 0:
        return f"{sign}{whole}"
    return f"{sign}{whole}.{str(frac).rjust(9, '0').rstrip('0')}"
