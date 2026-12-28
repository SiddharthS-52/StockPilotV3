"""Currency is configuration (decision D9), never part of a column or variable name."""
from __future__ import annotations

import math
import re

SYMBOLS = {"CAD": "CA$", "USD": "US$", "EUR": "€", "GBP": "£", "AUD": "A$", "NZD": "NZ$", "MXN": "MX$", "INR": "₹"}


class CurrencyError(ValueError):
    pass


def validate_currency(code) -> str:
    """An ISO-4217 style code such as 'CAD'. Explicit: there is no default."""
    if not isinstance(code, str) or not re.fullmatch(r"[A-Z]{3}", code.strip().upper() or ""):
        raise CurrencyError(f"a 3-letter currency code is required (for example 'CAD'), got {code!r}")
    return code.strip().upper()


def format_money(value, currency: str, *, missing: str = "Cost missing") -> str:
    """`CA$1,234.50`; unknown codes print as `XYZ 1,234.50`; None/NaN/inf print `missing`."""
    code = validate_currency(currency)
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return missing
    if not math.isfinite(amount):
        return missing
    symbol = SYMBOLS.get(code)
    sign = "-" if amount < 0 else ""
    body = f"{abs(amount):,.2f}"
    return f"{sign}{symbol}{body}" if symbol else f"{sign}{code} {body}"
