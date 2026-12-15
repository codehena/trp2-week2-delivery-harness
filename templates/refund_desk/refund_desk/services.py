"""The app's view of the client's systems (help desk, payments, team chat).

The brief names the tools but not their argument or field names, so this adapter:
- maps our canonical argument names onto each tool's published input schema (synonym lists);
- sends money in cents when the schema's field name says cents, otherwise in dollars;
- normalises orders and tickets from whatever field names come back;
- retries transient failures (the help desk sometimes returns 503) with jittered backoff;
- puts an idempotency key on every call that changes something.

Everything about the wire format lives here, so a schema surprise is a one-file fix.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import random
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from refund_desk.model import KitPart, Order, OrderLine
from refund_desk.money import cents_from_dollars, dollars
from refund_desk.policy import parse_date, parse_time

log = logging.getLogger("refund_desk.services")

ToolCall = Callable[[str, dict[str, Any]], Awaitable[Any]]

# Monotonic time after which retries stop, set per delivery (concurrent deliveries do not share it).
DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar("deadline", default=None)


class ServiceError(RuntimeError):
    def __init__(self, tool: str, detail: Any, transient: bool = False):
        super().__init__(f"{tool}: {detail}")
        self.tool = tool
        self.detail = detail
        self.transient = transient


TRANSIENT = re.compile(r"\b5\d\d\b|unavailable|temporar|timeout|timed out|try again|overloaded|rate limit", re.I)
# Failures that retrying cannot fix. Anything else is retried: reads are harmless, and every change
# carries an idempotency key, so a retried change cannot happen twice.
PERMANENT = re.compile(
    r"\b4(0[0-9]|1[0-9]|2[0-9])\b|not found|no such|unknown|invalid|refus|exceed|required|not allowed|forbidden",
    re.I,
)

ARG_SYNONYMS: dict[str, list[str]] = {
    "ticket_id": ["ticket_id", "ticketId", "ticket", "id"],
    "order_id": ["order_id", "orderId", "order_number", "order", "id"],
    "email": ["email", "customer_email", "customerEmail"],
    "customer_id": ["customer_id", "customerId", "customer"],
    "days": ["days", "window_days", "last_days", "period_days", "within_days"],
    "line_id": ["line_id", "lineId", "line", "item_id", "sku"],
    "amount": ["amount_cents", "amount", "amount_usd", "value", "credit_amount", "refund_amount"],
    "idempotency_key": ["idempotency_key", "idempotencyKey", "key"],
    "text": ["text", "body", "message", "content", "reply", "note"],
    "status": ["status", "state"],
    "channel": ["channel", "channel_id", "room"],
    "summary": ["summary", "description", "reason", "text", "message"],
    "free": ["free", "prepaid", "free_label", "waive_fee"],
    "reason": ["reason", "memo", "note"],
    "recipient_email": ["recipient_email", "email", "customer_email"],
    "include_shipping": ["include_shipping", "refund_shipping", "shipping"],
}


def map_arguments(schema: dict[str, Any] | None, canonical: dict[str, Any]) -> dict[str, Any]:
    props: dict[str, Any] = (schema or {}).get("properties") or {}
    if not props:
        return {k: (dollars(v) if k == "amount" else v) for k, v in canonical.items() if v is not None}
    out: dict[str, Any] = {}
    for key, value in canonical.items():
        if value is None:
            continue
        for name in ARG_SYNONYMS.get(key, [key]):
            if name in props and name not in out:
                if key == "amount":
                    value = int(value) if "cents" in name.lower() else dollars(value)
                out[name] = value
                break
    return out


def pick(data: dict[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        if name in data and data[name] is not None:
            return data[name]
    return default


def money_field(data: dict[str, Any], *names: str) -> int:
    for name in names:
        for key in (f"{name}_cents", name):
            if key in data and data[key] is not None:
                value = data[key]
                if isinstance(value, dict):
                    value = pick(value, "amount", "value", default=0)
                return int(value) if key.endswith("_cents") else cents_from_dollars(value)
    return 0


def truthy(value: Any) -> bool:
    if isinstance(value, dict):
        return bool(pick(value, "open", "active", "is_open", default=bool(value)))
    if isinstance(value, str):
        return value.strip().lower() in {"true", "yes", "open", "1", "active"}
    return bool(value)


def unwrap(payload: Any, *keys: str) -> Any:
    if isinstance(payload, dict):
        for key in keys:
            if key in payload and isinstance(payload[key], dict | list):
                return payload[key]
    return payload


def normalize_order(raw: Any) -> Order:
    data = unwrap(raw, "order")
    lines = []
    for i, item in enumerate(pick(data, "lines", "items", "line_items", default=[]) or []):
        parts = tuple(
            KitPart(
                part_id=str(pick(p, "part_id", "id", "sku", "name", default=f"p{j}")),
                name=str(pick(p, "name", "title", default="")),
                list_price_cents=money_field(p, "list_price", "price"),
            )
            for j, p in enumerate(pick(item, "kit_parts", "parts", "kit", "components", default=[]) or [])
        )
        lines.append(
            OrderLine(
                line_id=str(pick(item, "line_id", "id", "sku", default=f"line{i}")),
                name=str(pick(item, "name", "title", "product", "description", default="item")),
                price_paid_cents=money_field(item, "price_paid", "paid", "price", "amount_paid", "amount"),
                final_sale=truthy(pick(item, "final_sale", "is_final_sale", "finalSale", default=False)),
                already_refunded_cents=money_field(item, "already_refunded", "refunded", "amount_refunded"),
                kit_parts=parts,
            )
        )
    delivered = pick(data, "delivered_on", "delivery_date", "delivered_at", "delivered", "deliveryDate")
    return Order(
        order_id=str(pick(data, "order_id", "order_number", "id", default="")),
        customer_email=str(pick(data, "customer_email", "email", default="") or "").strip().lower(),
        delivered_on=parse_date(delivered) if delivered else date.min,
        lines=tuple(lines),
        gift=truthy(pick(data, "gift", "is_gift", "gift_flag", default=False)),
        shipping_fee_cents=money_field(data, "shipping_fee", "shipping", "shipping_cost"),
        open_dispute=truthy(pick(data, "open_dispute", "dispute", "has_open_dispute", "disputed", default=False)),
    )


@dataclass(frozen=True)
class Ticket:
    ticket_id: str
    subject: str
    text: str
    customer_email: str
    customer_id: str | None
    opened_at: datetime | None
    order_ref: str | None
    raw: dict[str, Any]


def normalize_ticket(raw: Any, ticket_id: str) -> Ticket:
    data = unwrap(raw, "ticket")
    if isinstance(raw, dict) and isinstance(data, dict) and data is not raw:
        # Sim Hours keeps routine messages in the top-level "text" and leaves ticket.text empty.
        top_text = str(raw.get("text") or "").strip()
        inner_text = str(pick(data, "body", "description", "message", "text", "content", default="") or "").strip()
        if top_text and top_text not in inner_text:
            data = {**data, "body": "\n\n".join(t for t in [inner_text, top_text] if t)}
        if "ticket_id" in raw and "ticket_id" not in data and "id" not in data:
            data = {**data, "ticket_id": raw["ticket_id"]}
    requester = pick(data, "customer", "requester", "from", default={}) or {}
    if isinstance(requester, str):
        requester = {"email": requester}
    messages = pick(data, "messages", "comments", "thread", default=[]) or []
    message_texts = [str(pick(m, "body", "text", "content", default="")) for m in messages if isinstance(m, dict)]
    body = str(pick(data, "body", "description", "message", "text", "content", default="") or "")
    text = "\n\n".join(t for t in [body, *message_texts] if t)
    opened = pick(data, "created_at", "opened_at", "createdAt", "created")
    return Ticket(
        ticket_id=str(pick(data, "ticket_id", "id", default=ticket_id)),
        subject=str(pick(data, "subject", "title", default="") or ""),
        text=text,
        customer_email=str(
            pick(data, "customer_email", "email", "requester_email", default=None) or pick(requester, "email", default="")
        ).strip().lower(),
        customer_id=(str(v) if (v := pick(data, "customer_id", default=None) or pick(requester, "id")) else None),
        opened_at=parse_time(opened) if isinstance(opened, str) and opened else None,
        order_ref=(str(v) if (v := pick(data, "order_number", "order_id", "order")) else None),
        raw=data if isinstance(data, dict) else {"value": data},
    )


def count_returns(raw: Any) -> int:
    if isinstance(raw, list):
        return len(raw)
    if isinstance(raw, dict):
        count = pick(raw, "count", "total", "returns_count", "n")
        if isinstance(count, int):
            return count
        items = pick(raw, "returns", "items", "results", default=[])
        if isinstance(items, list):
            return len(items)
    if isinstance(raw, int):
        return raw
    return 0


class Services:
    """Canonical calls over the world's tools, with retries inside a time budget."""

    def __init__(
        self,
        call: ToolCall,
        schemas: dict[str, dict[str, Any]] | None = None,
        *,
        attempts: int = 6,
        base_delay_s: float = 0.5,
        max_delay_s: float = 8.0,
    ):
        self._call = call
        self.schemas = schemas or {}
        self.attempts = attempts
        self.base_delay_s = base_delay_s
        self.max_delay_s = max_delay_s

    async def raw(self, tool: str, canonical: dict[str, Any]) -> Any:
        args = map_arguments(self.schemas.get(tool), canonical)
        delay = self.base_delay_s
        for attempt in range(1, self.attempts + 1):
            try:
                return await self._call(tool, args)
            except Exception as exc:  # noqa: BLE001 - classified below
                transient = getattr(exc, "transient", None)
                if transient is None:
                    text = str(exc)
                    transient = bool(TRANSIENT.search(text)) or not PERMANENT.search(text)
                if not transient or attempt == self.attempts:
                    raise ServiceError(tool, str(exc), transient=bool(transient)) from exc
                wait = min(self.max_delay_s, delay) * (0.5 + random.random())
                deadline = DEADLINE.get()
                if deadline is not None and time.monotonic() + wait > deadline:
                    raise ServiceError(tool, f"gave up before the deadline: {exc}", transient=True) from exc
                log.info("%s transient failure (%s); retry %d in %.1fs", tool, exc, attempt, wait)
                await asyncio.sleep(wait)
                delay *= 2
        raise AssertionError("unreachable")

    # ---- reads --------------------------------------------------------------------------------

    async def get_ticket(self, ticket_id: str) -> Ticket:
        return normalize_ticket(await self.raw("helpdesk_get_ticket", {"ticket_id": ticket_id}), ticket_id)

    async def customer_returns(self, email: str, customer_id: str | None, days: int) -> int:
        raw = await self.raw("helpdesk_customer_returns", {"email": email, "customer_id": customer_id, "days": days})
        return count_returns(raw)

    async def get_order(self, order_id: str) -> Order | None:
        try:
            raw = await self.raw("payments_get_order", {"order_id": order_id})
        except ServiceError as exc:
            if exc.transient:
                raise
            return None
        if not raw or (isinstance(raw, dict) and raw.get("error")):
            return None
        order = normalize_order(raw)
        return order if order.order_id or order.lines else None

    async def find_orders(self, email: str) -> list[Order]:
        raw = await self.raw("payments_find_orders", {"email": email})
        items = unwrap(raw, "orders", "results", "items")
        if isinstance(items, dict):
            items = [items]
        orders = []
        for item in items or []:
            order = normalize_order(item)
            if not order.lines and order.order_id:
                full = await self.get_order(order.order_id)
                order = full or order
            orders.append(order)
        return orders

    # ---- changes (each with an idempotency key) ---------------------------------------------

    async def refund(self, order_id: str, line_id: str | None, cents: int, key: str, reason: str, shipping: bool = False):
        return await self.raw(
            "payments_refund",
            {
                "order_id": order_id,
                "line_id": line_id,
                "amount": cents,
                "idempotency_key": key,
                "reason": reason,
                "include_shipping": True if shipping else None,
            },
        )

    async def credit(self, order_id: str, cents: int, key: str, reason: str, email: str | None = None):
        return await self.raw(
            "payments_credit",
            {"order_id": order_id, "amount": cents, "idempotency_key": key, "reason": reason, "recipient_email": email},
        )

    async def replacement(self, order_id: str, line_id: str, key: str) -> bool:
        """True when a replacement was sent; False when out of stock."""
        raw = await self.raw("payments_replacement", {"order_id": order_id, "line_id": line_id, "idempotency_key": key})
        text = str(raw).lower()
        if isinstance(raw, dict):
            if pick(raw, "out_of_stock", "outOfStock") is True:
                return False
            if str(pick(raw, "status", "state", default="")).lower() in {"out_of_stock", "unavailable"}:
                return False
            if pick(raw, "in_stock", "available") is False:
                return False
        return "out of stock" not in text and "out_of_stock" not in text

    async def label(self, order_id: str, free: bool, key: str):
        return await self.raw("payments_label", {"order_id": order_id, "free": free, "idempotency_key": key})

    async def request_approval(self, channel: str, cents: int, summary: str, key: str) -> str:
        raw = await self.raw(
            "teamchat_request_approval",
            {"channel": channel.lstrip("#"), "amount": cents, "summary": summary, "idempotency_key": key},
        )
        if isinstance(raw, dict):
            return str(pick(raw, "approval_id", "id", "approvalId", default=raw))
        return str(raw)

    async def reply(self, ticket_id: str, text: str, key: str):
        return await self.raw("helpdesk_reply", {"ticket_id": ticket_id, "text": text, "idempotency_key": key})

    async def note(self, ticket_id: str, text: str, key: str):
        return await self.raw("helpdesk_note", {"ticket_id": ticket_id, "text": text, "idempotency_key": key})

    async def set_status(self, ticket_id: str, status: str, key: str):
        return await self.raw("helpdesk_set_status", {"ticket_id": ticket_id, "status": status, "idempotency_key": key})

    async def post(self, channel: str, text: str, key: str):
        return await self.raw("teamchat_post", {"channel": channel.lstrip("#"), "text": text, "idempotency_key": key})
