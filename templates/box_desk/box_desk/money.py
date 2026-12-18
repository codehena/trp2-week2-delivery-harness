"""Money is integer minor units (cents) everywhere inside the app."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any


def cents_from_major(value: Any) -> int:
    """Parse "€1,234.50", "1234.5" or 1234.5 (major units) into cents."""
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        raise TypeError("bool is not money")
    text = str(value).replace("$", "").replace("€", "").replace("£", "").replace(",", "").strip()
    return int((Decimal(text) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def fmt(cents: int, symbol: str = "€") -> str:
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}{symbol}{cents // 100:,}.{cents % 100:02d}"
