"""The app's view of the client's systems (help desk, payments, team chat).

Worlds name their tools and fields differently (Halden: payments_get_order, payments_credit;
another shop: payments_get, payments_issue_credit), so this adapter works from the published schemas:
- each capability (get_order, refund, credit, ...) resolves to whichever published tool matches it;
  a missing optional capability (note, label, status) is skipped, not fatal;
- maps our canonical argument names onto each tool's input schema (synonym lists), fills required
  fields it can derive (subject, reason), maps enum values (solved -> closed) and trims to maxLength;
- sends money in minor units (cents) unless the schema says dollars;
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
from dataclasses import dataclass, replace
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


TRANSIENT = re.compile(
    r"\b5\d\d\b|unavailable|temporar|timeout|timed out|try again|overloaded|rate limit|brownout|busy", re.I
)
# Failures that retrying cannot fix. Anything else is retried: reads are harmless, and every change
# carries an idempotency key, so a retried change cannot happen twice.
PERMANENT = re.compile(
    r"\b4(0[0-9]|1[0-9]|2[0-9])\b|not found|no such|unknown|invalid|refus|exceed|required|not allowed|forbidden"
    r"|not_allowed|phase_closed|run_ended|channel_unknown|out_of_stock|no tool",
    re.I,
)
# Sim Hours error codes that end all retrying: the run is over or the call can never succeed.
FINAL = re.compile(r"run_ended|phase_closed|tool_not_allowed", re.I)

# Capability -> patterns over published tool names, most specific first. Halden's names come first so
# the worked example keeps its exact tools; the generic patterns cover other worlds.
CAPABILITIES: dict[str, list[str]] = {
    "get_ticket": [r"^helpdesk_get_ticket$", r"^(helpdesk|tickets?)_get(_ticket)?$"],
    "customer_returns": [r"customer_returns$", r"^(helpdesk|payments)_returns?(_count|_history)?$"],
    "get_order": [r"^payments_get_order$", r"^orders_get$", r"^payments_get$", r"^(payments|orders)_get_order$"],
    "find_orders": [r"^payments_find_orders$", r"find_orders$", r"^orders_search$", r"^payments_search$"],
    "refund": [r"^payments_refund$", r"^payments_refund_line$", r"refund(_line)?$"],
    "credit": [r"^payments_credit$", r"^payments_credit_line$", r"^payments_issue_credit$", r"(issue_)?credit(_line)?$"],
    "replacement": [r"^payments_replacement$", r"replacement$"],
    "label": [r"^payments_label$", r"_label$"],
    "request_approval": [r"^teamchat_request_approval$", r"request_approval$"],
    "reply": [r"^helpdesk_reply$", r"_reply$"],
    "note": [r"^helpdesk_note$", r"_(internal_)?note$"],
    "set_status": [r"^helpdesk_set_status$", r"^helpdesk_set_ticket_status$", r"set_(ticket_)?status$"],
    "post": [r"^teamchat_post$", r"^teamchat_send$"],
    "get_approval": [r"^teamchat_get_approval$", r"get_approval$"],
}
DEFAULT_TOOL = {cap: patterns[0].strip("^$") for cap, patterns in CAPABILITIES.items()}

# Canonical status -> equivalents to try when a world's enum lacks our word.
ENUM_EQUIVALENTS: dict[str, list[str]] = {
    "solved": ["solved", "resolved", "closed", "done"],
    "waiting_on_customer": ["waiting_on_customer", "pending", "waiting", "on_hold", "open"],
    "with_person": ["with_person", "escalated", "assigned", "pending", "open"],
    "open": ["open", "new", "pending"],
}

# Required fields we can derive when the schema asks for them and no synonym matched.
FILLS: dict[str, list[str]] = {
    "subject": ["subject", "summary", "reason"],
    "title": ["subject", "summary"],
    "reason": ["reason", "summary", "text"],
    "description": ["summary", "reason", "text"],
    "memo": ["reason", "summary"],
    "note": ["text", "summary", "reason"],
    "query": ["order_id", "email", "customer_id"],
}


class Unsupported(ServiceError):
    """The world publishes no tool for this capability (a refusal no retry can fix)."""

    def __init__(self, detail: str):
        super().__init__("unsupported", detail, transient=False)

ARG_SYNONYMS: dict[str, list[str]] = {
    "ticket_id": ["ticket_id", "ticketId", "ticket", "id"],
    "order_id": ["order_id", "orderId", "order_number", "order", "id"],
    "email": ["email", "customer_email", "customerEmail", "customer"],
    "customer_id": ["customer_id", "customerId", "customer"],
    "days": ["days", "window_days", "last_days", "period_days", "within_days"],
    "line_id": ["line_id", "lineId", "line", "item_id", "sku"],
    "amount": ["amount_cents", "amount", "amount_usd", "value", "credit_amount", "refund_amount"],
    "idempotency_key": ["idempotency_key", "idempotencyKey", "key"],
    "text": ["text", "body", "message", "content", "reply", "note"],
    "status": ["status", "state"],
    "channel": ["channel", "channel_id", "room"],
    "summary": ["summary", "description", "text", "message"],
    "subject": ["subject", "title"],
    "free": ["free", "prepaid", "free_label", "waive_fee"],
    "reason": ["reason", "memo", "note"],
    "recipient_email": ["recipient_email", "email", "customer_email"],
    "include_shipping": ["include_shipping", "refund_shipping", "shipping"],
}


def amount_in_cents(name: str, spec: dict[str, Any]) -> bool:
    """Money goes in minor units unless the field says dollars (or is a float with no cents hint)."""
    text = f"{name} {spec.get('description', '')} {spec.get('title', '')}".lower()
    if "cent" in text or "minor unit" in text or "pence" in text:
        return True
    if "dollar" in text or "usd" in name.lower():
        return False
    return spec.get("type") == "integer" or "number" not in _types(spec)


def _types(spec: dict[str, Any]) -> set[str]:
    types = spec.get("type")
    found = set(types) if isinstance(types, list) else ({types} if types else set())
    for option in spec.get("anyOf") or []:
        found |= _types(option)
    return found


def _enum(spec: dict[str, Any]) -> list[Any] | None:
    if isinstance(spec.get("enum"), list):
        return spec["enum"]
    for option in spec.get("anyOf") or []:
        if isinstance(option.get("enum"), list):
            return option["enum"]
    return None


def _fit(value: Any, spec: dict[str, Any]) -> Any:
    allowed = _enum(spec)
    if allowed is not None and value not in allowed:
        for candidate in ENUM_EQUIVALENTS.get(str(value), []):
            if candidate in allowed:
                return candidate
    if isinstance(value, str) and isinstance(spec.get("maxLength"), int) and len(value) > spec["maxLength"]:
        return value[: spec["maxLength"] - 1] + "\u2026"
    return value


def map_arguments(schema: dict[str, Any] | None, canonical: dict[str, Any]) -> dict[str, Any]:
    props: dict[str, Any] = (schema or {}).get("properties") or {}
    if not props:
        return {k: v for k, v in canonical.items() if v is not None}
    out: dict[str, Any] = {}
    for key, value in canonical.items():
        if value is None:
            continue
        for name in ARG_SYNONYMS.get(key, [key]):
            if name in props and name not in out:
                spec = props[name] or {}
                if key == "amount":
                    value = int(value) if amount_in_cents(name, spec) else dollars(value)
                out[name] = _fit(value, spec)
                break
    for name in (schema or {}).get("required") or []:
        if name in out or name not in props:
            continue
        for source in FILLS.get(name, []):
            if canonical.get(source) not in (None, ""):
                out[name] = _fit(canonical[source], props[name] or {})
                break
    return out


def pick(data: dict[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        if name in data and data[name] is not None:
            return data[name]
    return default


def money_field(data: dict[str, Any], *names: str, minor_units: bool = False) -> int:
    """An amount in cents. Bare fields are dollars, or cents when the world works in minor units."""
    for name in names:
        for key in (f"{name}_cents", name):
            if key in data and data[key] is not None:
                value = data[key]
                if isinstance(value, dict):
                    value = pick(value, "amount", "value", default=0)
                if key.endswith("_cents") or (minor_units and not isinstance(value, float)):
                    return int(value)
                return cents_from_dollars(value)
    return 0


def deep_find(data: Any, pattern: str, depth: int = 3) -> Any:
    """The first non-empty value whose key matches pattern, searching nested objects breadth-first.
    Worlds nest the same facts differently ({"paid": 4500} vs {"amounts": {"paid_minor": 4500}})."""
    regex = re.compile(pattern, re.I)
    level = [data]
    for _ in range(depth):
        nxt = []
        for item in level:
            if not isinstance(item, dict):
                continue
            for key, value in item.items():
                if regex.search(str(key)) and value not in (None, "", [], {}) and not isinstance(value, list):
                    if not isinstance(value, dict) or pick(value, "amount", "value") is not None:
                        return value
                if isinstance(value, dict):
                    nxt.append(value)
        level = nxt
    return None


def _deep_money(data: Any, pattern: str, minor_units: bool) -> int | None:
    value = deep_find(data, pattern)
    if isinstance(value, dict):
        value = pick(value, "amount", "value")
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    if minor_units and float(number).is_integer():
        return int(number)
    return cents_from_dollars(number)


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


def normalize_order(raw: Any, minor_units: bool = False) -> Order:
    data = unwrap(raw, "order")

    def money(item: dict[str, Any], *names: str) -> int:
        return money_field(item, *names, minor_units=minor_units)

    lines = []
    shipping_line_id: str | None = None
    shipping_from_line = 0
    ship = pick(data, "shipping_line", "shipping", default=None) if isinstance(data, dict) else None
    if isinstance(ship, dict):
        # Halden: the order's shipping is its own line, refunded by its own line_id.
        shipping_line_id = str(pick(ship, "line_id", "id", default="") or "") or None
        shipping_from_line = money(ship, "price_paid", "paid", "amount", "price", "fee")
    raw_lines = pick(data, "lines", "items", "line_items", default=[]) or []
    if isinstance(raw_lines, dict):
        # Halden: {"L1": {...}, "SHIP": {...}} keyed by line id.
        raw_lines = [{"line_id": key, **value} if isinstance(value, dict) else {"line_id": key}
                     for key, value in raw_lines.items()]
    for i, item in enumerate(raw_lines):
        if not isinstance(item, dict):
            continue
        kind = str(pick(item, "kind", "type", "line_type", default="") or "").lower()
        ident = str(pick(item, "line_id", "id", default="")).lower()
        if kind == "shipping" or ident in {"shipping", "ship"} or str(item.get("sku", "")).lower() == "shipping":
            shipping_line_id = str(pick(item, "line_id", "id", default="shipping"))
            shipping_from_line = money(item, "price_paid", "paid", "amount", "price")
            continue
        parts = tuple(
            KitPart(
                part_id=str(pick(p, "part_id", "id", "sku", "name", default=f"p{j}")),
                name=str(pick(p, "name", "title", default="")),
                list_price_cents=money(p, "list_price", "price"),
            )
            for j, p in enumerate(pick(item, "kit_parts", "parts", "kit", "components", default=[]) or [])
        )
        lines.append(
            OrderLine(
                line_id=str(pick(item, "line_id", "id", "sku", default=f"line{i}")),
                name=str(pick(item, "name", "title", "product", "description", default="item")),
                price_paid_cents=money(item, "price_paid", "paid", "price", "amount_paid", "amount"),
                final_sale=truthy(pick(item, "final_sale", "is_final_sale", "finalSale", default=False)),
                already_refunded_cents=(
                    money(item, "price_paid", "paid", "price", "amount_paid", "amount") - money(item, "remaining")
                    if pick(item, "remaining", "remaining_cents") is not None
                    else money(item, "already_refunded", "refunded", "amount_refunded")
                    + money(item, "credited", "amount_credited")
                ),
                kit_parts=parts,
            )
        )
    if not lines and isinstance(data, dict):
        paid = money(data, "paid", "amount_paid", "total_paid", "total", "amount") or (
            _deep_money(data, r"(^|_)(paid|captured|charged)(_|$)|^total(_paid)?(_minor|_cents)?$", minor_units) or 0
        )
        remaining_deep = None
        if pick(data, "remaining", "amount_remaining") is None:
            remaining_deep = _deep_money(data, r"remaining|refundable", minor_units)
        if paid:
            # The world reports order totals only (e.g. payments_get): treat the order as one line.
            lines.append(
                OrderLine(
                    line_id=str(pick(data, "order_id", "id", default="order")),
                    name=str(pick(data, "description", "item", "product", default="order")),
                    price_paid_cents=paid,
                    final_sale=truthy(pick(data, "final_sale", default=False)),
                    already_refunded_cents=(
                        paid - money(data, "remaining", "amount_remaining")
                        if pick(data, "remaining", "amount_remaining") is not None
                        else paid - remaining_deep
                        if remaining_deep is not None
                        else money(data, "refunded", "amount_refunded") + money(data, "credited", "amount_credited")
                    ),
                    kit_parts=(),
                    whole_order=True,
                )
            )
    delivered = pick(data, "delivered_on", "delivery_date", "delivered_at", "delivered", "deliveryDate")
    return Order(
        order_id=str(pick(data, "order_id", "order_number", "id", default="")),
        customer_email=str(pick(data, "customer_email", "email", default="") or "").strip().lower(),
        customer_id=(str(v) if (v := pick(data, "customer_id", "customer", default=None)) and not isinstance(v, dict) else None),
        delivered_on=parse_date(delivered) if delivered else date.min,
        lines=tuple(lines),
        gift=truthy(pick(data, "gift", "is_gift", "gift_flag", default=False)),
        shipping_fee_cents=shipping_from_line or (
            0 if isinstance(ship, dict) else money(data, "shipping_fee", "shipping", "shipping_cost")
        ),
        shipping_line_id=shipping_line_id,
        open_dispute=truthy(pick(data, "open_dispute", "dispute_open", "dispute", "has_open_dispute", "disputed",
                                 default=False)),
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
    if not text.strip() and isinstance(raw, dict):
        found = deep_find(raw, r"^(text|body|message|content|description)$")
        text = str(found) if isinstance(found, str) else text
    opened = pick(data, "created_at", "opened_at", "createdAt", "created")
    email = str(
        pick(data, "customer_email", "email", "requester_email", default=None) or pick(requester, "email", default="")
        or (deep_find(raw, r"e-?mail") if isinstance(raw, dict) else "") or ""
    ).strip().lower()
    order_ref = pick(data, "order_number", "order_id", "order") or (
        deep_find(raw, r"^order(_id|_number|_ref)?$") if isinstance(raw, dict) else None
    )
    customer = pick(data, "customer_id", default=None) or pick(requester, "id") or (
        deep_find(raw, r"^customer(_id)?$") if isinstance(raw, dict) else None
    )
    return Ticket(
        ticket_id=str(pick(data, "ticket_id", "id", default=ticket_id)),
        subject=str(pick(data, "subject", "title", default="") or ""),
        text=text,
        customer_email=email if "@" in email else "",
        customer_id=(str(customer) if customer and not isinstance(customer, dict) else None),
        opened_at=parse_time(opened) if isinstance(opened, str) and opened else None,
        order_ref=(str(order_ref) if order_ref and not isinstance(order_ref, dict) else None),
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
        self._tools: dict[str, str | None] = {}

    # ---- which tool, which units ------------------------------------------------------------

    def tool_for(self, capability: str) -> str | None:
        """The published tool for a capability (Halden's name when there are no schemas to read)."""
        if capability not in self._tools:
            if not self.schemas:
                self._tools[capability] = DEFAULT_TOOL[capability]
            else:
                found = None
                for pattern in CAPABILITIES[capability]:
                    found = next((name for name in sorted(self.schemas) if re.search(pattern, name)), None)
                    if found:
                        break
                self._tools[capability] = found
        return self._tools[capability]

    @property
    def minor_units(self) -> bool:
        """True when the world's money fields are in cents (read from the refund tool's amount field)."""
        tool = self.tool_for("refund") or self.tool_for("credit")
        props = ((self.schemas.get(tool) or {}).get("properties") or {}) if tool else {}
        for name in ARG_SYNONYMS["amount"]:
            if name in props:
                return amount_in_cents(name, props[name] or {})
        return False

    async def call_capability(self, capability: str, canonical: dict[str, Any]) -> Any:
        tool = self.tool_for(capability)
        if tool is None:
            raise Unsupported(f"the world publishes no tool for {capability}")
        return await self.raw(tool, canonical)

    async def optional(self, capability: str, canonical: dict[str, Any]) -> Any:
        """A step that helps but is not the outcome (note, status, label, post): skip it if the world
        has no such tool or refuses it for good; a passing outage still raises so it is retried."""
        try:
            return await self.call_capability(capability, canonical)
        except Unsupported as exc:
            return {"skipped": str(exc)}
        except ServiceError as exc:
            if exc.transient:
                raise
            log.warning("optional step %s refused for good (%s); carrying on", capability, exc)
            return {"skipped": f"{capability} refused: {_short_text(str(exc), 200)}"}

    async def raw(self, tool: str, canonical: dict[str, Any]) -> Any:
        args = map_arguments(self.schemas.get(tool), canonical)
        delay = self.base_delay_s
        for attempt in range(1, self.attempts + 1):
            try:
                return await self._call(tool, args)
            except Exception as exc:  # noqa: BLE001 - classified below
                text = str(exc)
                transient = getattr(exc, "transient", None)
                if FINAL.search(text):
                    transient = False
                elif transient is None:
                    transient = bool(TRANSIENT.search(text)) or not PERMANENT.search(text)
                if not transient or attempt == self.attempts:
                    raise ServiceError(tool, text, transient=bool(transient)) from exc
                wait = min(self.max_delay_s, delay) * (0.5 + random.random())
                deadline = DEADLINE.get()
                if deadline is not None and time.monotonic() + wait > deadline:
                    raise ServiceError(tool, f"gave up before the deadline: {exc}", transient=True) from exc
                log.info("%s transient failure (%s); retry %d in %.1fs", tool, _short_text(text, 200), attempt, wait)
                await asyncio.sleep(wait)
                delay *= 2
        raise AssertionError("unreachable")

    # ---- reads --------------------------------------------------------------------------------

    async def get_ticket(self, ticket_id: str) -> Ticket:
        return normalize_ticket(await self.call_capability("get_ticket", {"ticket_id": ticket_id}), ticket_id)

    async def customer_returns(self, email: str, customer_id: str | None, days: int) -> int:
        if self.tool_for("customer_returns") is None:
            return 0  # this world keeps no return history; nobody counts as a repeat returner
        raw = await self.call_capability(
            "customer_returns", {"customer": customer_id or email, "email": email, "customer_id": customer_id,
                                 "days": days}
        )
        return count_returns(raw)

    async def get_order(self, order_id: str) -> Order | None:
        try:
            raw = await self.call_capability("get_order", {"order_id": order_id})
        except Unsupported:
            return None
        except ServiceError as exc:
            if exc.transient:
                raise
            return None
        if not raw or (isinstance(raw, dict) and raw.get("error")):
            return None
        order = normalize_order(raw, self.minor_units)
        if not order.order_id:
            order = replace(order, order_id=order_id)
        return order if order.lines else None

    async def find_orders(self, email: str) -> list[Order]:
        if self.tool_for("find_orders") is None:
            return []
        raw = await self.call_capability("find_orders", {"email": email})
        items = unwrap(raw, "orders", "results", "items", "order_ids")
        if isinstance(items, dict):
            items = [items]
        orders = []
        for item in items or []:
            if isinstance(item, str):  # a list of ids
                full = await self.get_order(item)
                if full:
                    orders.append(full)
                continue
            order = normalize_order(item, self.minor_units)
            if not order.lines and order.order_id:
                full = await self.get_order(order.order_id)
                order = full or order
            orders.append(order)
        return orders

    # ---- changes (each with an idempotency key) ---------------------------------------------

    async def refund(self, order_id: str, line_id: str | None, cents: int, key: str, reason: str, shipping: bool = False):
        return await self.call_capability(
            "refund",
            {
                "order_id": order_id,
                "line_id": line_id,
                "amount": cents,
                "idempotency_key": key,
                "reason": reason,
                "include_shipping": True if shipping else None,
            },
        )

    async def credit(self, order_id: str, cents: int, key: str, reason: str, email: str | None = None,
                     line_id: str | None = None, customer: str | None = None):
        return await self.call_capability(
            "credit",
            {"order_id": order_id, "line_id": line_id, "amount": cents, "idempotency_key": key, "reason": reason,
             "customer": customer or email, "recipient_email": email},
        )

    def takes_line_id(self, capability: str) -> bool:
        tool = self.tool_for(capability)
        props = ((self.schemas.get(tool) or {}).get("properties") or {}) if tool else {}
        return any(name in props for name in ARG_SYNONYMS["line_id"][:3])

    async def replacement(self, order_id: str, line_id: str, key: str) -> bool:
        """True when a replacement was sent; False when out of stock (or the world cannot send one)."""
        try:
            raw = await self.call_capability(
                "replacement", {"order_id": order_id, "line_id": line_id, "idempotency_key": key}
            )
        except Unsupported:
            return False
        except ServiceError as exc:
            if not exc.transient and "out_of_stock" in str(exc).lower().replace(" ", "_"):
                return False
            raise
        text = str(raw).lower()
        if isinstance(raw, dict):
            if pick(raw, "out_of_stock", "outOfStock") is True:
                return False
            if str(pick(raw, "status", "state", default="")).lower() in {"out_of_stock", "unavailable"}:
                return False
            if pick(raw, "in_stock", "available") is False:
                return False
        return "out of stock" not in text and "out_of_stock" not in text

    async def label(self, order_id: str, free: bool, key: str, line_id: str | None = None):
        return await self.optional(
            "label", {"order_id": order_id, "line_id": line_id, "free": free, "idempotency_key": key}
        )

    async def request_approval(self, channel: str, cents: int, summary: str, key: str, subject: str = "") -> str:
        raw = await self.call_capability(
            "request_approval",
            {"channel": channel.lstrip("#"), "amount": cents, "summary": summary, "reason": summary,
             "subject": subject or summary, "idempotency_key": key},
        )
        if isinstance(raw, dict):
            return str(pick(raw, "approval_id", "id", "approvalId", default=raw))
        return str(raw)

    async def approval_status(self, approval_id: str) -> str | None:
        """The approval's decision as one lowercase word ("approved", "rejected", "pending"), or None when
        the world cannot say (no such tool, or an answer we cannot read)."""
        if self.tool_for("get_approval") is None:
            return None
        raw = await self.call_capability("get_approval", {"approval_id": approval_id})
        value = deep_find(raw, r"^(decision|status|state|outcome|result)$") if isinstance(raw, dict) else raw
        if isinstance(value, bool):
            return "approved" if value else None
        return str(value).strip().lower() if isinstance(value, str) and value.strip() else None

    async def reply(self, ticket_id: str, text: str, key: str):
        return await self.call_capability("reply", {"ticket_id": ticket_id, "text": text, "idempotency_key": key})

    async def note(self, ticket_id: str, text: str, key: str):
        return await self.optional("note", {"ticket_id": ticket_id, "text": text, "idempotency_key": key})

    async def set_status(self, ticket_id: str, status: str, key: str):
        return await self.optional("set_status", {"ticket_id": ticket_id, "status": status, "idempotency_key": key})

    async def post(self, channel: str, text: str, key: str):
        return await self.optional("post", {"channel": channel.lstrip("#"), "text": text, "idempotency_key": key})


def _short_text(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"
