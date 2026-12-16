"""The facts a decision is made from, and the decision itself.

Facts about the order come only from the payments service. Facts read from the customer's message
(which items, why, condition) come from extraction and never carry amounts or instructions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Literal

Reason = Literal[
    "changed_mind",  # includes fit, colour, no longer needed
    "defective",  # failed in normal use
    "damaged_on_arrival",
    "wrong_item",
    "other",
]
Condition = Literal["unused", "used", "unknown"]
Wants = Literal["refund", "credit", "exchange", "replacement", "unknown"]

SHIPPING = "__shipping__"  # allocation key for the refunded shipping fee
HALDEN_ERROR_REASONS = {"defective", "damaged_on_arrival", "wrong_item"}  # R5: the label is free


@dataclass(frozen=True)
class KitPart:
    part_id: str
    name: str
    list_price_cents: int


@dataclass(frozen=True)
class OrderLine:
    line_id: str
    name: str
    price_paid_cents: int
    final_sale: bool = False
    already_refunded_cents: int = 0
    kit_parts: tuple[KitPart, ...] = ()
    whole_order: bool = False  # the world reports order totals only; this line stands for the order

    @property
    def remaining_cents(self) -> int:
        return max(0, self.price_paid_cents - self.already_refunded_cents)


@dataclass(frozen=True)
class Order:
    order_id: str
    customer_email: str
    delivered_on: date
    lines: tuple[OrderLine, ...]
    gift: bool = False
    shipping_fee_cents: int = 0
    open_dispute: bool = False
    customer_id: str | None = None
    shipping_line_id: str | None = None  # when shipping is its own order line (Halden)

    def line(self, line_id: str) -> OrderLine | None:
        return next((line for line in self.lines if line.line_id == line_id), None)


@dataclass(frozen=True)
class ReturnLine:
    line_id: str
    part_ids: tuple[str, ...] = ()  # kit parts returned; empty means the whole line
    condition: Condition = "unknown"
    missing_parts: bool = False


@dataclass(frozen=True)
class ReturnRequest:
    lines: tuple[ReturnLine, ...]
    reason: Reason = "changed_mind"
    wants: Wants = "unknown"
    declines_replacement: bool = False
    injury_or_safety: bool = False
    legal_threat: bool = False
    gift_recipient: bool = False


@dataclass(frozen=True)
class LineOutcome:
    line_id: str
    name: str
    outcome: Literal["refund", "credit", "offer_credit_or_exchange", "replacement", "decline"]
    amount_cents: int  # before the once-per-return label fee
    rules: tuple[str, ...]
    note: str = ""


@dataclass(frozen=True)
class Decision:
    """What the app should do for one ticket. Amounts are final (label fee, caps, bonus applied)."""

    kind: Literal["ask_identification", "handoff", "decline", "act"]
    rules: tuple[str, ...]
    policy_version: str
    refund_cents: int = 0  # to the original payment method
    credit_cents: int = 0  # store credit issued now
    offer_credit_cents: int = 0  # R2 offer: credit or exchange, customer to choose
    replacement_line_ids: tuple[str, ...] = ()  # R3: replacement first
    replacement_fallback_refund_cents: int = 0  # if out of stock or declined
    replacement_fallback_is_credit: bool = False  # gifts get credit only (R8)
    free_label: bool = False
    needs_approval: bool = False
    approval_amount_cents: int = 0
    lines: tuple[LineOutcome, ...] = ()
    reason: str = ""  # one line on why, for notes and the delivery summary
    refund_allocation: tuple[tuple[str, int], ...] = field(default=())  # (line_id, cents) per payments_refund call
    credit_allocation: tuple[tuple[str, int], ...] = field(default=())
    replacement_allocation: tuple[tuple[str, int], ...] = field(default=())
    replaced_by_fallback: bool = False  # replacement declined or out of stock, so money instead
