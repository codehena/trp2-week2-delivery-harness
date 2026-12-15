"""Money is integer cents everywhere inside the app. Rounding is half-up to the cent, once, where a
fraction appears (kit share, percentage deduction, bonus)."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any


def cents_from_dollars(value: Any) -> int:
    """Parse "$1,234.50", "1234.5", 1234.5 or 1234 (dollars) into cents."""
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        raise TypeError("bool is not money")
    text = str(value).replace("$", "").replace(",", "").strip()
    return int((Decimal(text) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def fraction_of(cents: int, numerator: int, denominator: int) -> int:
    """cents × numerator ÷ denominator, rounded half-up to the cent."""
    if denominator == 0:
        raise ZeroDivisionError("fraction with zero denominator")
    return int((Decimal(cents) * numerator / denominator).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def percent_of(cents: int, percent: int | float | Decimal) -> int:
    return int((Decimal(cents) * Decimal(str(percent)) / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def fmt(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}${cents // 100:,}.{cents % 100:02d}"


def dollars(cents: int) -> float:
    return round(cents / 100, 2)
