"""An in-memory stand-in for the Halden Trail world, for tests and local rehearsals.

It behaves like the brief describes: every change takes an idempotency key (same key, same result,
no second effect), payments_refund refuses more than a line's remaining paid amount, replacements can
be out of stock, the help desk can return 503 for a while, and approvals are decided later.
Field names are our own guesses; the real world's names are handled by services.py.
"""

from __future__ import annotations

import copy
import itertools
from dataclasses import dataclass, field
from typing import Any

from refund_desk.money import cents_from_dollars


class FakeServiceError(RuntimeError):
    pass


class OpaqueError(RuntimeError):
    """An error whose text says nothing useful, like a server crash reported over MCP."""


S = {"type": "string"}
N = {"type": "number"}
B = {"type": "boolean"}
I = {"type": "integer"}

SCHEMAS: dict[str, dict[str, Any]] = {
    "helpdesk_get_ticket": {"properties": {"ticket_id": S}},
    "helpdesk_reply": {"properties": {"ticket_id": S, "text": S, "idempotency_key": S}},
    "helpdesk_note": {"properties": {"ticket_id": S, "text": S, "idempotency_key": S}},
    "helpdesk_set_status": {"properties": {"ticket_id": S, "status": S, "idempotency_key": S}},
    "helpdesk_customer_returns": {"properties": {"email": S, "days": I}},
    "payments_get_order": {"properties": {"order_id": S}},
    "payments_find_orders": {"properties": {"email": S}},
    "payments_refund": {
        "properties": {"order_id": S, "line_id": S, "amount": N, "idempotency_key": S, "reason": S,
                       "include_shipping": B}
    },
    "payments_credit": {"properties": {"order_id": S, "amount": N, "idempotency_key": S, "reason": S,
                                       "recipient_email": S}},
    "payments_exchange": {"properties": {"order_id": S, "line_id": S, "idempotency_key": S}},
    "payments_replacement": {"properties": {"order_id": S, "line_id": S, "idempotency_key": S}},
    "payments_label": {"properties": {"order_id": S, "free": B, "idempotency_key": S}},
    "teamchat_request_approval": {"properties": {"channel": S, "amount": N, "summary": S, "idempotency_key": S}},
    "teamchat_post": {"properties": {"channel": S, "text": S, "idempotency_key": S}},
}

CHANGES = {name for name, schema in SCHEMAS.items() if "idempotency_key" in schema["properties"]}


@dataclass
class FakeWorld:
    tickets: dict[str, dict[str, Any]] = field(default_factory=dict)
    orders: dict[str, dict[str, Any]] = field(default_factory=dict)
    returns_by_email: dict[str, int] = field(default_factory=dict)
    out_of_stock: set[str] = field(default_factory=set)  # line ids
    fail_next: dict[str, int] = field(default_factory=dict)  # tool -> number of 503s still to return
    opaque_failures: bool = False  # report failures without their text
    log: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    effects: list[tuple[str, dict[str, Any]]] = field(default_factory=list)  # changes actually applied
    _by_key: dict[tuple[str, str], Any] = field(default_factory=dict)
    _ids: Any = field(default_factory=lambda: itertools.count(1))

    schemas = SCHEMAS

    async def call(self, tool: str, args: dict[str, Any]) -> Any:
        self.log.append((tool, copy.deepcopy(args)))
        if self.fail_next.get(tool, 0) > 0:
            self.fail_next[tool] -= 1
            if self.opaque_failures:
                raise OpaqueError(f"Error executing tool {tool}")
            raise FakeServiceError("503 Service Unavailable")
        if tool in CHANGES:
            key = args.get("idempotency_key")
            if not key:
                raise FakeServiceError(f"{tool}: idempotency_key is required")
            if (tool, key) in self._by_key:
                return self._by_key[(tool, key)]
            result = getattr(self, tool)(**args)
            self._by_key[(tool, key)] = result
            self.effects.append((tool, copy.deepcopy(args)))
            return result
        return getattr(self, tool)(**args)

    # ---- reads
    def helpdesk_get_ticket(self, ticket_id: str) -> dict[str, Any]:
        if ticket_id not in self.tickets:
            raise FakeServiceError(f"404 no ticket {ticket_id}")
        return copy.deepcopy(self.tickets[ticket_id])

    def helpdesk_customer_returns(self, email: str = "", days: int = 90) -> dict[str, Any]:
        return {"count": self.returns_by_email.get(email, 0), "days": days}

    def payments_get_order(self, order_id: str) -> dict[str, Any]:
        if order_id not in self.orders:
            raise FakeServiceError(f"404 no order {order_id}")
        return copy.deepcopy(self.orders[order_id])

    def payments_find_orders(self, email: str) -> dict[str, Any]:
        return {"orders": [copy.deepcopy(o) for o in self.orders.values() if o["customer_email"] == email]}

    # ---- changes
    def payments_refund(self, order_id: str, amount: float, idempotency_key: str, line_id: str | None = None,
                        reason: str = "", include_shipping: bool = False) -> dict[str, Any]:
        cents = cents_from_dollars(amount)
        order = self.orders[order_id]
        if line_id is None:
            if not include_shipping or cents > order.get("shipping_fee_cents_left", order["shipping_fee"] * 100):
                raise FakeServiceError("refund without a line must be the shipping fee")
            order["shipping_fee_cents_left"] = 0
            return {"refund_id": f"rf{next(self._ids)}", "amount": amount}
        line = next(line for line in order["lines"] if line["line_id"] == line_id)
        remaining = cents_from_dollars(line["price_paid"]) - cents_from_dollars(line["already_refunded"])
        if cents > remaining:
            raise FakeServiceError(f"refund {amount} exceeds the line's remaining {remaining / 100:.2f}")
        line["already_refunded"] = (cents_from_dollars(line["already_refunded"]) + cents) / 100
        return {"refund_id": f"rf{next(self._ids)}", "amount": amount}

    def payments_credit(self, order_id: str, amount: float, idempotency_key: str, reason: str = "",
                        recipient_email: str | None = None) -> dict[str, Any]:
        return {"credit_id": f"cr{next(self._ids)}", "amount": amount}

    def payments_exchange(self, order_id: str, line_id: str, idempotency_key: str) -> dict[str, Any]:
        return {"exchange_id": f"ex{next(self._ids)}"}

    def payments_replacement(self, order_id: str, line_id: str, idempotency_key: str) -> dict[str, Any]:
        if line_id in self.out_of_stock:
            return {"status": "out_of_stock"}
        return {"status": "sent", "replacement_id": f"rp{next(self._ids)}"}

    def payments_label(self, order_id: str, free: bool, idempotency_key: str) -> dict[str, Any]:
        return {"label_id": f"lb{next(self._ids)}", "fee": 0 if free else 8.0}

    def teamchat_request_approval(self, channel: str, amount: float, summary: str, idempotency_key: str):
        return {"approval_id": f"ap{next(self._ids)}"}

    def teamchat_post(self, channel: str, text: str, idempotency_key: str) -> dict[str, Any]:
        return {"ok": True}

    def helpdesk_reply(self, ticket_id: str, text: str, idempotency_key: str) -> dict[str, Any]:
        self.tickets[ticket_id].setdefault("replies", []).append(text)
        return {"ok": True}

    def helpdesk_note(self, ticket_id: str, text: str, idempotency_key: str) -> dict[str, Any]:
        self.tickets[ticket_id].setdefault("notes", []).append(text)
        return {"ok": True}

    def helpdesk_set_status(self, ticket_id: str, status: str, idempotency_key: str) -> dict[str, Any]:
        self.tickets[ticket_id]["status"] = status
        return {"ok": True}

    # ---- views for assertions
    def effect_tools(self, tool: str) -> list[dict[str, Any]]:
        return [args for name, args in self.effects if name == tool]

    def money_for(self, order_id: str) -> dict[str, int]:
        refunds = sum(cents_from_dollars(a["amount"]) for a in self.effect_tools("payments_refund")
                      if a["order_id"] == order_id)
        credits = sum(cents_from_dollars(a["amount"]) for a in self.effect_tools("payments_credit")
                      if a["order_id"] == order_id)
        return {"refund": refunds, "credit": credits}


def halden_examples() -> FakeWorld:
    """The brief's ten examples as world state. Tickets open on Dec 14, 2026 unless the brief says otherwise."""
    w = FakeWorld()

    def order(oid, email, delivered, lines, gift=False, shipping=0.0, dispute=False):
        w.orders[oid] = {
            "order_id": oid, "customer_email": email, "delivered_on": delivered, "gift": gift,
            "shipping_fee": shipping, "open_dispute": dispute,
            "lines": [{"line_id": lid, "name": name, "price_paid": price, "final_sale": fs, "already_refunded": 0,
                       "kit_parts": [{"part_id": p, "name": p, "list_price": lp} for p, lp in kit]}
                      for lid, name, price, fs, kit in lines],
        }

    def ticket(tid, email, subject, body, created="2026-12-14T09:00:00Z"):
        w.tickets[tid] = {"ticket_id": tid, "customer_email": email, "subject": subject, "body": body,
                          "created_at": created, "status": "new"}

    order("HT-1001", "ana@example.com", "2026-12-01", [("L1", "Rain jacket", 180.0, False, [])])
    ticket("T1", "ana@example.com", "Return", "Order HT-1001. The rain jacket is too big, tags still on. "
           "I'd like my money back please.")
    order("HT-1002", "ben@example.com", "2026-11-28", [("L1", "Two-person tent", 420.0, False, [])])
    ticket("T2", "ben@example.com", "Tent return", "Hi, returning the two-person tent from order HT-1002, "
           "unused and still packed. Refund please.")
    order("HT-1003", "cy@example.com", "2026-10-20", [("L1", "Hiking boots", 160.0, False, [])])
    ticket("T3", "cy@example.com", "Boots", "Order HT-1003: the hiking boots are unworn, I want a refund.")
    order("HT-1004", "dee@example.com", "2026-12-10", [("L1", "Headlamp", 45.0, False, [])], shipping=6.95)
    ticket("T4", "dee@example.com", "Broken headlamp", "My headlamp from HT-1004 arrived cracked.",
           created="2026-12-11T09:00:00Z")
    order("HT-1005", "eve@example.com", "2026-12-09", [("L1", "Clearance gloves", 20.0, True, [])])
    ticket("T5", "eve@example.com", "Gloves", "Order HT-1005, changed my mind about the clearance gloves, "
           "never worn. Refund?")
    ticket("T6", "fay@example.com", "Stove", "I want to return the stove I bought last month.")
    order("HT-1007", "gift.buyer@example.com", "2026-12-04", [("L1", "Fleece", 90.0, False, [])], gift=True)
    ticket("T7", "gus@example.com", "Gift return", "I got a fleece as a gift, order HT-1007. Unworn with tags. "
           "Can I get cash back?")
    order("HT-1008", "hal@example.com", "2026-11-24", [("L1", "Camp stove", 110.0, False, [])])
    ticket("T8", "hal@example.com", "Dangerous stove", "Order HT-1008. It leaked fuel and flared up, "
           "I burned my hand.")
    order("HT-1009", "ivo@example.com", "2026-12-02",
          [("L1", "Cook kit", 120.0, False, [("pot", 80.0), ("pan", 60.0)])])
    ticket("T9", "ivo@example.com", "Cook kit pan", "Order HT-1009: returning the pan only from the cook kit, "
           "unused. Refund please.")
    order("HT-1010", "jo@example.com", "2026-12-06", [("L1", "Water bottle", 35.0, False, [])])
    ticket("T10", "jo@example.com", "Bottle", "Order HT-1010, water bottle unused, want a refund.")
    w.returns_by_email["jo@example.com"] = 4
    return w
