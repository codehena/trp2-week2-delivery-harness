"""The box desk's view of the client's systems: help desk, orders and subscriptions, payments, kitchen
schedule and team chat.

Worlds name tools and fields differently, so this adapter works from the published schemas:
- each capability resolves to whichever published tool matches it;
- canonical argument names are mapped onto each tool's input schema (synonyms, required fills, enums,
  maxLength); money goes in minor units;
- orders, subscriptions, money, cutoffs and tickets are normalised from whatever field names come back;
- transient failures are retried with jittered backoff inside the delivery's time budget; refusals that a
  retry cannot fix (exceeds_remaining, not found, invalid) stop at once;
- every change carries an idempotency key.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import random
import re
import time as _time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, time
from typing import Any

from box_desk.model import Cutoff, Cutoffs, Item, Money, Order, Subscription, day_index, parse_clock, to_local
from box_desk.money import cents_from_major
from box_desk.policy import parse_time

log = logging.getLogger("box_desk.services")

ToolCall = Callable[[str, dict[str, Any]], Awaitable[Any]]
DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar("deadline", default=None)


class ServiceError(RuntimeError):
    def __init__(self, tool: str, detail: Any, transient: bool = False):
        super().__init__(f"{tool}: {detail}")
        self.tool = tool
        self.detail = detail
        self.transient = transient

    @property
    def exceeds_remaining(self) -> bool:
        return "exceeds_remaining" in str(self.detail).lower().replace(" ", "_")

    @property
    def merged(self) -> bool:
        return bool(re.search(r"merged", str(self.detail), re.I))


class Unsupported(ServiceError):
    def __init__(self, detail: str):
        super().__init__("unsupported", detail, transient=False)


TRANSIENT = re.compile(
    r"\b5\d\d\b|unavailable|temporar|timeout|timed out|try again|overloaded|rate limit|brownout|busy", re.I
)
PERMANENT = re.compile(
    r"\b4(0[0-9]|1[0-9]|2[0-9])\b|not found|no such|unknown|invalid|refus|exceed|required|not allowed|forbidden"
    r"|not_allowed|phase_closed|run_ended|channel_unknown|merged|no tool|conflict",
    re.I,
)
FINAL = re.compile(r"run_ended|phase_closed|tool_not_allowed|exceeds_remaining", re.I)

CAPABILITIES: dict[str, list[str]] = {
    "get_ticket": [r"^helpdesk_get_ticket$", r"^(helpdesk|tickets?)_get(_ticket)?$"],
    "search_tickets": [r"^helpdesk_search$", r"^helpdesk_find"],
    "get_order": [r"^orders_get$", r"^orders_get_order$"],
    "search_orders": [r"^orders_search$", r"^orders_find"],
    "get_subscription": [r"^orders_get_subscription$", r"get_subscription$"],
    "money": [r"^payments_get$", r"^payments_get_order$"],
    "skip": [r"^orders_subscription_skip$", r"subscription_skip$"],
    "swap": [r"^orders_subscription_swap$", r"subscription_swap$"],
    "pause": [r"^orders_subscription_pause$", r"subscription_pause$"],
    "cancel": [r"^orders_subscription_cancel$", r"subscription_cancel$"],
    "address": [r"^orders_update_address$", r"update_address$"],
    "refund": [r"^payments_refund$"],
    "credit": [r"^payments_issue_credit$", r"^payments_credit$"],
    "request_approval": [r"^teamchat_request_approval$", r"request_approval$"],
    "get_approval": [r"^teamchat_get_approval$", r"get_approval$"],
    "reply": [r"^helpdesk_reply$"],
    "set_status": [r"^helpdesk_set_status$"],
    "merge": [r"^helpdesk_merge$"],
    "post": [r"^teamchat_post$"],
    "cutoffs": [r"^kitchen_get_cutoffs$", r"cutoffs$"],
    "packing_report": [r"^kitchen_file_packing_report$", r"packing_report$"],
}
DEFAULT_TOOL = {cap: patterns[0].strip("^$") for cap, patterns in CAPABILITIES.items()}

ENUM_EQUIVALENTS: dict[str, list[str]] = {
    "solved": ["solved", "resolved", "closed", "done"],
    "pending": ["pending", "waiting_on_customer", "waiting", "on_hold", "open"],
    "open": ["open", "new", "pending"],
    "closed": ["closed", "solved"],
}
ARG_SYNONYMS: dict[str, list[str]] = {
    "ticket_id": ["ticket_id", "ticketId", "ticket", "id"],
    "into_ticket_id": ["into_ticket_id", "into", "target_ticket_id", "merge_into"],
    "order_id": ["order_id", "orderId", "order", "id"],
    "subscription_id": ["subscription_id", "subscriptionId", "subscription", "id"],
    "customer": ["customer", "customer_id", "email", "query"],
    "query": ["query", "q", "search", "customer", "order_id"],
    "amount": ["amount", "amount_cents", "amount_minor", "value"],
    "idempotency_key": ["idempotency_key", "idempotencyKey", "key"],
    "text": ["text", "body", "message", "content"],
    "status": ["status", "state"],
    "channel": ["channel", "channel_id", "room"],
    "subject": ["subject", "title"],
    "reason": ["reason", "memo", "note"],
    "week": ["week", "week_of", "week_start"],
    "until_week": ["until_week", "until", "resume_week"],
    "meal": ["meal", "meal_id", "new_meal", "to_meal"],
    "address": ["address", "new_address", "delivery_address"],
    "summary": ["summary", "report", "text"],
    "approval_id": ["approval_id", "id"],
    "page_id": ["page_id", "id"],
}
FILLS: dict[str, list[str]] = {"subject": ["subject", "reason"], "reason": ["reason", "summary", "text"],
                               "summary": ["summary", "text"], "query": ["query", "order_id", "customer"]}


def _enum(spec: dict[str, Any]) -> list[Any] | None:
    if isinstance(spec.get("enum"), list):
        return spec["enum"]
    for option in spec.get("anyOf") or []:
        if isinstance(option, dict) and isinstance(option.get("enum"), list):
            return option["enum"]
    return None


def _types(spec: dict[str, Any]) -> set[str]:
    types = spec.get("type")
    found = set(types) if isinstance(types, list) else ({types} if types else set())
    for option in spec.get("anyOf") or []:
        if isinstance(option, dict):
            found |= _types(option)
    return found


def _fit(value: Any, spec: dict[str, Any]) -> Any:
    allowed = _enum(spec)
    if allowed is not None and value not in allowed:
        for candidate in ENUM_EQUIVALENTS.get(str(value), []):
            if candidate in allowed:
                return candidate
    if isinstance(value, str) and isinstance(spec.get("maxLength"), int) and len(value) > spec["maxLength"]:
        return value[: spec["maxLength"] - 1] + "…"
    if "integer" in _types(spec) and isinstance(value, str) and value.isdigit():
        return int(value)
    return value


def amount_value(name: str, spec: dict[str, Any], cents: int) -> Any:
    """Minor units unless the field clearly asks for major units (a float named in euros/dollars)."""
    text = f"{name} {spec.get('description', '')}".lower()
    if "minor" in text or "cent" in text or "integer" in _types(spec):
        return int(cents)
    if re.search(r"\b(euro|eur|dollar|major)\b", text):
        return round(cents / 100, 2)
    return int(cents)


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
                out[name] = amount_value(name, spec, value) if key == "amount" else _fit(value, spec)
                break
    for name in (schema or {}).get("required") or []:
        if name in out or name not in props:
            continue
        for source in FILLS.get(name, []):
            if canonical.get(source) not in (None, ""):
                out[name] = _fit(canonical[source], props[name] or {})
                break
    return out


# ---- reading what comes back -------------------------------------------------------------------------


def pick(data: Any, *names: str, default: Any = None) -> Any:
    if not isinstance(data, dict):
        return default
    for name in names:
        if name in data and data[name] not in (None, ""):
            return data[name]
    return default


def unwrap(payload: Any, *keys: str) -> Any:
    if isinstance(payload, dict):
        for key in keys:
            if key in payload and isinstance(payload[key], dict | list):
                return payload[key]
    return payload


def deep_find(data: Any, pattern: str, depth: int = 4) -> Any:
    regex = re.compile(pattern, re.I)
    level = [data]
    for _ in range(depth):
        nxt = []
        for item in level:
            if isinstance(item, list):
                nxt.extend(x for x in item if isinstance(x, dict | list))
                continue
            if not isinstance(item, dict):
                continue
            for key, value in item.items():
                if regex.search(str(key)) and value not in (None, "", [], {}):
                    return value
                if isinstance(value, dict | list):
                    nxt.append(value)
        level = nxt
    return None


def minor(data: dict[str, Any], *names: str) -> int | None:
    """An amount in minor units: *_cents / *_minor fields and integers as they are; floats and money
    strings are major units."""
    for name in names:
        for key in (f"{name}_minor", f"{name}_cents", name):
            if key in data and data[key] is not None and not isinstance(data[key], bool):
                value = data[key]
                if isinstance(value, dict):
                    value = pick(value, "amount", "minor", "value", default=0)
                if isinstance(value, int) or key.endswith(("_minor", "_cents")):
                    return int(value)
                if isinstance(value, float):
                    return cents_from_major(value) if not value.is_integer() else int(value)
                try:
                    return cents_from_major(value)
                except Exception:  # noqa: BLE001
                    continue
    return None


def truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"true", "yes", "1", "office", "business"}
    return bool(value)


def as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, str):
        return [p.strip() for p in re.split(r"[,;/]", value) if p.strip()]
    if isinstance(value, dict):
        return [{"name": k, **v} if isinstance(v, dict) else {"name": k, "value": v} for k, v in value.items()]
    return list(value) if isinstance(value, list | tuple) else [value]


def _allergens(value: Any) -> tuple[str, ...]:
    out = []
    for entry in as_list(value):
        if isinstance(entry, dict):
            entry = pick(entry, "name", "allergen", "value", default="")
        text = str(entry).strip().lower()
        if text and text not in ("none", "n/a"):
            out.append(text)
    return tuple(out)


def parse_local(value: Any, tz: str) -> datetime | None:
    """A delivery time as naive local wall time in tz. An offset or Z is converted; a bare date is noon."""
    if not value:
        return None
    text = str(value).strip()
    try:
        if len(text) == 10:
            return datetime.fromisoformat(text + "T12:00:00")
        moment = parse_time(text)
    except ValueError:
        return None
    return to_local(moment, tz) if moment.tzinfo else moment


def normalize_order(raw: Any, default_tz: str = "Europe/Dublin") -> Order:
    data = unwrap(raw, "order")
    if not isinstance(data, dict):
        data = {}
    tz = str(pick(data, "tz", "timezone", "time_zone", default="") or deep_find(data, r"^(tz|time_?zone)$") or default_tz)
    items = []
    for i, entry in enumerate(as_list(pick(data, "items", "lines", "line_items", "meals", "contents", default=[]))):
        if not isinstance(entry, dict):
            items.append(Item(name=str(entry), price_cents=0))
            continue
        qty = int(pick(entry, "qty", "quantity", "count", default=1) or 1)
        # A line total when the world gives one; otherwise a unit price times the quantity (DEFAULT: a bare
        # "price" is per unit).
        price = minor(entry, "line_total", "total", "price_paid", "paid", "amount_paid", "amount")
        if price is None:
            unit = minor(entry, "unit_price", "unit_price_paid", "price")
            price = unit * qty if unit is not None else None
        items.append(Item(
            name=str(pick(entry, "name", "item", "title", "meal", "product", "dish", "description", "sku",
                          default=f"item {i + 1}")),
            price_cents=price or 0, qty=max(1, qty), allergens=_allergens(pick(entry, "allergens", default=())),
            kind=str(pick(entry, "kind", "type", "line_type", "category", default="") or "").lower(),
        ))
    kind = " ".join(str(pick(data, k, default="")) for k in ("account_type", "customer_type", "type", "segment",
                                                              "channel", "kind")).lower()
    customer = pick(data, "customer_id", "customer", default=None)
    office = "office" in kind or "business" in kind or truthy(pick(data, "office", "is_office", default=False)) or (
        isinstance(customer, str) and customer.lower().startswith(("office", "biz")))
    address = pick(data, "address", "delivery_address", "shipping_address", default="")
    if isinstance(address, dict):
        address = ", ".join(str(v) for v in address.values() if v)
    sub = pick(data, "subscription_id", default=None) or (
        pick(data, "subscription") if isinstance(pick(data, "subscription"), str) else None
    ) or deep_find(data, r"^subscription(_id)?$")
    if isinstance(sub, dict):
        sub = pick(sub, "subscription_id", "id")
    email = pick(data, "customer_email", "email", default="") or deep_find(data, r"e-?mail") or ""
    return Order(
        order_id=str(pick(data, "order_id", "id", "order_number", default="")),
        customer_id=str(customer) if customer and not isinstance(customer, dict) else (
            str(pick(customer, "id", "customer_id")) if isinstance(customer, dict) and pick(customer, "id", "customer_id")
            else None),
        customer_email=str(email).strip().lower() if isinstance(email, str) else "",
        subscription_id=str(sub) if sub else None,
        delivery_at=parse_local(pick(data, "delivered_at", "delivery_at", "deliver_at", "delivery_date",
                                     "scheduled_for", "delivery_time", "delivers_at", "delivery"), tz),
        tz=tz,
        items=tuple(items),
        office=office,
        address=str(address or ""),
        raw=data,
    )


WEEK_VALUE = re.compile(r"^\d{4}-W\d{1,2}$|^\d{4}-\d{2}-\d{2}$")


def _week_sample(data: Any, depth: int = 4) -> str | None:
    level = [data]
    for _ in range(depth):
        nxt = []
        for item in level:
            if isinstance(item, dict):
                for key, value in item.items():
                    if "week" in str(key).lower():
                        for v in as_list(value):
                            if isinstance(v, str) and WEEK_VALUE.match(v.strip()):
                                return v.strip()
                    if isinstance(value, dict | list):
                        nxt.append(value)
            elif isinstance(item, list):
                nxt.extend(x for x in item if isinstance(x, dict | list))
        level = nxt
    return None


def normalize_subscription(raw: Any) -> Subscription:
    data = unwrap(raw, "subscription")
    if not isinstance(data, dict):
        data = {}
    meals: dict[str, tuple[str, ...]] = {}
    for entry in as_list(pick(data, "menu", "available_meals", "meal_options", "options", "catalogue", "meals",
                              default=[])):
        if isinstance(entry, dict):
            name = pick(entry, "name", "meal", "title", "id")
            if name and ("allergens" in entry or "contains" in entry):
                meals[str(name)] = _allergens(pick(entry, "allergens", "contains", default=()))
    return Subscription(
        subscription_id=str(pick(data, "subscription_id", "id", default="")),
        status=str(pick(data, "status", "state", default="active")),
        allergens=_allergens(pick(data, "allergens", "allergies", "exclusions", "dietary_exclusions", default=())
                             or deep_find(data, r"^allerg")),
        meals=meals,
        week_sample=_week_sample(data),
        delivery_day=str(pick(data, "delivery_day", "day", default="") or "") or None,
        raw=data,
    )


def normalize_money(raw: Any) -> Money:
    data = unwrap(raw, "payment", "payments", "amounts")
    if not isinstance(data, dict):
        data = {}
    paid = minor(data, "paid", "amount_paid", "charged", "captured", "total") or 0
    refunded = minor(data, "refunded", "amount_refunded") or 0
    credited = minor(data, "credited", "amount_credited", "credit") or 0
    remaining = minor(data, "remaining", "amount_remaining", "refundable")
    if remaining is None:
        remaining = max(0, paid - refunded - credited)
    return Money(paid, refunded, credited, remaining)


def _cutoff_from(delivery_day: int, value: Any) -> Cutoff | None:
    if isinstance(value, dict):
        day = day_index(pick(value, "cutoff_day", "day", "weekday"))
        clock = parse_clock(pick(value, "cutoff_time", "time", "at", "cutoff", default=""))
        before = pick(value, "days_before", "days_prior")
        if day is None and before is not None:
            day = (delivery_day - int(before)) % 7
        local = pick(value, "cutoff_local", "cutoff_at", "local")
        if (day is None or clock is None) and isinstance(local, str):
            return _cutoff_from(delivery_day, local)
        if day is None or clock is None:
            return None
        return Cutoff(delivery_day, day, clock)
    text = str(value or "")
    day = day_index(text.split()[0]) if text.split() else None
    clock = parse_clock(text)
    if day is None:
        match = re.search(r"(\d{4}-\d{2}-\d{2})", text)
        if match:
            day = datetime.fromisoformat(match.group(1)).weekday()
    if day is None or clock is None:
        return None
    return Cutoff(delivery_day, day, clock)


def normalize_cutoffs(raw: Any, default_tz: str = "Europe/Dublin") -> Cutoffs:
    data = raw if isinstance(raw, dict | list) else {}
    tz = str(pick(data, "tz", "timezone", "time_zone", default="") or default_tz) if isinstance(data, dict) else default_tz
    entries = data
    if isinstance(data, dict):
        entries = pick(data, "cutoffs", "days", "schedule", "delivery_days", default=None)
        if entries is None:
            entries = {k: v for k, v in data.items() if day_index(k) is not None and k.lower()[:3] in
                       {d[:3] for d in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")}}
    found: dict[int, Cutoff] = {}
    if isinstance(entries, dict):
        for key, value in entries.items():
            day = day_index(key)
            if day is not None and (cut := _cutoff_from(day, value)):
                found[day] = cut
    elif isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            day = day_index(pick(entry, "delivery_day", "day", "delivery", "weekday"))
            if day is None:
                continue
            value = pick(entry, "cutoff", "packing_cutoff", "cutoff_local", "cutoff_at", default=None)
            if isinstance(value, dict | str):
                cut = _cutoff_from(day, value)
            else:
                cut = _cutoff_from(day, {k: v for k, v in entry.items() if k not in ("delivery_day", "day")})
            if cut:
                found[day] = cut
    return Cutoffs(tz=tz, by_delivery_day=found)


@dataclass(frozen=True)
class Ticket:
    ticket_id: str
    subject: str
    text: str
    customer_email: str
    customer_id: str | None
    opened_at: datetime | None
    order_ref: str | None
    status: str
    merged_into: str | None
    raw: dict[str, Any]


def normalize_ticket(raw: Any, ticket_id: str) -> Ticket:
    data = unwrap(raw, "ticket")
    if isinstance(raw, dict) and isinstance(data, dict) and data is not raw:
        top_text = str(raw.get("text") or "").strip()
        inner = str(pick(data, "body", "description", "message", "text", "content", default="") or "").strip()
        if top_text and top_text not in inner:
            data = {**data, "body": "\n\n".join(t for t in [inner, top_text] if t)}
        # Larkspur keeps merged_into (and the ticket id) beside the nested ticket, not inside it.
        for key in ("merged_into", "ticket_id"):
            if raw.get(key) not in (None, "") and data.get(key) in (None, ""):
                data = {**data, key: raw[key]}
    if not isinstance(data, dict):
        data = {"value": data}
    requester = pick(data, "customer", "requester", "from", default={}) or {}
    if isinstance(requester, str):
        requester = {"email": requester} if "@" in requester else {"id": requester}
    messages = pick(data, "messages", "comments", "thread", default=[]) or []
    message_texts = [str(pick(m, "body", "text", "content", default="")) for m in messages if isinstance(m, dict)]
    body = str(pick(data, "body", "description", "message", "text", "content", default="") or "")
    text = "\n\n".join(t for t in dict.fromkeys([body, *message_texts]) if t)
    opened = pick(data, "created_at", "opened_at", "createdAt", "created")
    email = str(pick(data, "customer_email", "email", "requester_email", default="") or
                pick(requester, "email", default="") or "").strip().lower()
    order_ref = pick(data, "order_id", "order_number", "order")
    customer = pick(data, "customer_id", default=None) or pick(requester, "id", "customer_id")
    merged = pick(data, "merged_into", "merged_into_ticket_id", "merged_to", default=None)
    if isinstance(merged, dict):
        merged = pick(merged, "ticket_id", "id")
    return Ticket(
        ticket_id=str(pick(data, "ticket_id", "id", default=ticket_id)),
        subject=str(pick(data, "subject", "title", default="") or ""),
        text=text,
        customer_email=email if "@" in email else "",
        customer_id=str(customer) if customer and not isinstance(customer, dict) else None,
        opened_at=parse_time(opened) if isinstance(opened, str) and opened else None,
        order_ref=str(order_ref) if order_ref and not isinstance(order_ref, dict) else None,
        status=str(pick(data, "status", "state", default="") or ""),
        merged_into=str(merged) if merged else None,
        raw=data,
    )


def ids_from(raw: Any, *keys: str) -> list[str]:
    items = unwrap(raw, *keys, "results", "items", "ids")
    out = []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, str | int):
            out.append(str(item))
        elif isinstance(item, dict):
            value = pick(item, "ticket_id", "order_id", "id")
            if value:
                out.append(str(value))
    return out


class Services:
    """Canonical calls over the world's tools, with retries inside a time budget."""

    def __init__(self, call: ToolCall, schemas: dict[str, dict[str, Any]] | None = None, *,
                 attempts: int = 6, base_delay_s: float = 0.5, max_delay_s: float = 8.0):
        self._call = call
        self.schemas = schemas or {}
        self.attempts = attempts
        self.base_delay_s = base_delay_s
        self.max_delay_s = max_delay_s
        self._tools: dict[str, str | None] = {}
        self.cutoff_cache: Cutoffs | None = None

    def tool_for(self, capability: str) -> str | None:
        if capability not in self._tools:
            if not self.schemas:
                self._tools[capability] = DEFAULT_TOOL[capability]
            else:
                found = None
                for pattern in CAPABILITIES[capability]:
                    found = next((n for n in sorted(self.schemas) if re.search(pattern, n)), None)
                    if found:
                        break
                self._tools[capability] = found
        return self._tools[capability]

    async def call_capability(self, capability: str, canonical: dict[str, Any]) -> Any:
        tool = self.tool_for(capability)
        if tool is None:
            raise Unsupported(f"the world publishes no tool for {capability}")
        return await self.raw(tool, canonical)

    async def optional(self, capability: str, canonical: dict[str, Any]) -> Any:
        try:
            return await self.call_capability(capability, canonical)
        except Unsupported as exc:
            return {"skipped": str(exc)}
        except ServiceError as exc:
            if exc.transient:
                raise
            log.warning("optional step %s refused for good (%s); carrying on", capability, exc)
            return {"skipped": f"{capability} refused: {str(exc)[:200]}"}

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
                if deadline is not None and _time.monotonic() + wait > deadline:
                    raise ServiceError(tool, f"gave up before the deadline: {exc}", transient=True) from exc
                log.info("%s transient failure (%s); retry %d in %.1fs", tool, text[:200], attempt, wait)
                await asyncio.sleep(wait)
                delay *= 2
        raise AssertionError("unreachable")

    # ---- reads
    async def get_ticket(self, ticket_id: str) -> Ticket:
        return normalize_ticket(await self.call_capability("get_ticket", {"ticket_id": ticket_id}), ticket_id)

    async def search_tickets(self, query: str) -> list[str]:
        if self.tool_for("search_tickets") is None:
            return []
        return ids_from(await self.call_capability("search_tickets", {"query": query}), "tickets", "ticket_ids")

    async def get_order(self, order_id: str, default_tz: str) -> Order | None:
        try:
            raw = await self.call_capability("get_order", {"order_id": order_id})
        except Unsupported:
            return None
        except ServiceError as exc:
            if exc.transient:
                raise
            return None
        if not raw:
            return None
        order = normalize_order(raw, default_tz)
        if not order.order_id:
            from dataclasses import replace

            order = replace(order, order_id=order_id)
        return order

    async def search_orders(self, customer: str) -> list[str]:
        if self.tool_for("search_orders") is None:
            return []
        try:
            raw = await self.call_capability("search_orders", {"customer": customer, "query": customer})
        except ServiceError as exc:
            if exc.transient:
                raise
            return []
        return ids_from(raw, "orders", "order_ids")

    async def get_subscription(self, subscription_id: str) -> Subscription | None:
        try:
            raw = await self.call_capability("get_subscription", {"subscription_id": subscription_id})
        except Unsupported:
            return None
        except ServiceError as exc:
            if exc.transient:
                raise
            return None
        sub = normalize_subscription(raw)
        if not sub.subscription_id:
            from dataclasses import replace

            sub = replace(sub, subscription_id=subscription_id)
        return sub

    async def money(self, order_id: str) -> Money | None:
        try:
            return normalize_money(await self.call_capability("money", {"order_id": order_id}))
        except Unsupported:
            return None

    async def cutoffs(self, default_tz: str) -> Cutoffs:
        if self.cutoff_cache is not None and self.cutoff_cache.by_delivery_day:
            return self.cutoff_cache
        try:
            raw = await self.call_capability("cutoffs", {})
        except Unsupported:
            return Cutoffs(tz=default_tz)
        self.cutoff_cache = normalize_cutoffs(raw, default_tz)
        return self.cutoff_cache

    async def approval_status(self, approval_id: str) -> str | None:
        if self.tool_for("get_approval") is None:
            return None
        raw = await self.call_capability("get_approval", {"approval_id": approval_id})
        value = deep_find(raw, r"^(decision|status|state|outcome|result)$") if isinstance(raw, dict) else raw
        if isinstance(value, bool):
            return "approved" if value else None
        return str(value).strip().lower() if isinstance(value, str) and value.strip() else None

    # ---- changes (each with an idempotency key)
    async def change(self, op: str, args: dict[str, Any], key: str) -> Any:
        return await self.call_capability(op, {**args, "idempotency_key": key})

    async def request_approval(self, channel: str, cents: int, reason: str, subject: str, key: str) -> str:
        raw = await self.call_capability("request_approval", {
            "channel": channel.lstrip("#"), "amount": cents, "reason": reason, "subject": subject, "idempotency_key": key})
        if isinstance(raw, dict):
            return str(pick(raw, "approval_id", "id", "approvalId", default=json.dumps(raw)))
        return str(raw)

    async def reply(self, ticket_id: str, text: str, key: str) -> Any:
        return await self.call_capability("reply", {"ticket_id": ticket_id, "text": text, "idempotency_key": key})

    async def set_status(self, ticket_id: str, status: str, key: str) -> Any:
        return await self.optional("set_status", {"ticket_id": ticket_id, "status": status, "idempotency_key": key})

    async def merge(self, ticket_id: str, into: str, key: str) -> Any:
        return await self.call_capability("merge", {"ticket_id": ticket_id, "into_ticket_id": into,
                                                    "idempotency_key": key})

    async def post(self, channel: str, text: str, key: str) -> Any:
        return await self.optional("post", {"channel": channel.lstrip("#"), "text": text, "idempotency_key": key})

    async def packing_report(self, week: str, summary: str, key: str) -> Any:
        return await self.call_capability("packing_report", {"week": week, "summary": summary,
                                                             "idempotency_key": key})
