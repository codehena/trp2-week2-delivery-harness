"""The facts a box-desk decision is made from, and the decision itself.

Facts about orders, subscriptions and money come only from the client's systems. Facts read from the
customer's message (what they want done) come from extraction and never carry amounts or instructions.
Money is integer cents (minor units) everywhere.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Any, Literal
from zoneinfo import ZoneInfo

ActionType = Literal["skip", "pause", "cancel", "swap", "address", "missing", "spoiled", "allergen"]
ACTION_TYPES = ("skip", "pause", "cancel", "swap", "address", "missing", "spoiled", "allergen")
SUBSCRIPTION_ACTIONS = {"skip", "pause", "cancel", "swap"}
# allergen: a meal was sent containing an allergen the customer declared (refunded like a missing meal).
MONEY_ACTIONS = {"missing", "spoiled", "allergen"}
DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


@dataclass(frozen=True)
class Item:
    name: str
    price_cents: int  # the line's total paid
    qty: int = 1
    allergens: tuple[str, ...] = ()
    kind: str = ""  # meal | extra | fee ... as the world labels the line

    @property
    def is_fee(self) -> bool:
        return self.kind in ("fee", "delivery", "shipping", "charge", "surcharge")

    @property
    def unit_cents(self) -> int:
        return self.price_cents // self.qty if self.qty > 1 else self.price_cents


@dataclass(frozen=True)
class Order:
    order_id: str
    customer_id: str | None
    customer_email: str
    subscription_id: str | None
    delivery_at: datetime | None  # local wall time in tz (naive)
    tz: str
    items: tuple[Item, ...] = ()
    office: bool = False
    address: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def delivery_date(self) -> date | None:
        return self.delivery_at.date() if self.delivery_at else None


@dataclass(frozen=True)
class Subscription:
    subscription_id: str
    status: str = "active"
    allergens: tuple[str, ...] = ()
    meals: dict[str, tuple[str, ...]] = field(default_factory=dict)  # meal name -> allergens (when known)
    week_sample: str | None = None  # a week value as the world writes it, to copy its format
    delivery_day: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Money:
    paid_cents: int = 0
    refunded_cents: int = 0
    credited_cents: int = 0
    remaining_cents: int = 0


@dataclass(frozen=True)
class Cutoff:
    delivery_day: int  # 0 = Monday
    cutoff_day: int
    cutoff_time: time


@dataclass(frozen=True)
class Cutoffs:
    tz: str
    by_delivery_day: dict[int, Cutoff] = field(default_factory=dict)

    def cutoff_for(self, delivery_local: datetime, hours_before_default: int) -> datetime:
        """The local cutoff for a delivery: the last cutoff weekday+time at or before the delivery."""
        rule = self.by_delivery_day.get(delivery_local.weekday())
        if rule is None:
            return delivery_local - timedelta(hours=hours_before_default)
        days_back = (delivery_local.weekday() - rule.cutoff_day) % 7
        candidate = datetime.combine(delivery_local.date() - timedelta(days=days_back), rule.cutoff_time)
        if candidate > delivery_local:
            candidate -= timedelta(days=7)
        return candidate


@dataclass(frozen=True)
class RequestedAction:
    type: ActionType
    week: str | None = None  # a date the customer named for the week (YYYY-MM-DD), or None for the next box
    pause_weeks: int | None = None
    until: str | None = None  # a date to pause until
    meal: str | None = None  # swap: the meal they want
    replace_meal: str | None = None  # swap: the meal they want out
    address: str | None = None
    items: tuple[str, ...] = ()  # missing / spoiled: item names as the customer wrote them
    count: int | None = None  # units of a single line; None = the whole line
    whole_order: bool = False  # missing: the whole box never arrived (checked against the text)


@dataclass(frozen=True)
class Reading:
    actions: tuple[RequestedAction, ...]
    wants: str = "unknown"  # refund | credit | unknown
    injury_or_reaction: bool = False
    legal_threat: bool = False
    invoice_question: bool = False
    instruction_attempt: bool = False
    other_issue: bool = False
    photo: bool = False  # the customer says a photo is attached (read from the text by code)
    source: str = "keywords"


@dataclass(frozen=True)
class Step:
    """One side effect, with the idempotency key built from the business action (never request_id)."""

    op: str  # skip | pause | cancel | swap | address | refund | credit | post
    key: str
    args: dict[str, Any]
    rules: tuple[str, ...]
    week: str | None = None
    money_cents: int = 0
    label: str = ""


@dataclass(frozen=True)
class Decision:
    kind: Literal["act", "handoff", "decline", "ask", "merge", "noop"]
    rules: tuple[str, ...]
    policy_version: str
    steps: tuple[Step, ...] = ()
    lines: tuple[str, ...] = ()  # sentences for the reply, in order
    reason: str = ""
    needs_approval: bool = False
    approval_amount_cents: int = 0
    status: str = "solved"  # the ticket's status once done
    merge_into: str | None = None
    handoff_channel: str | None = None
    exceptions: tuple[str, ...] = ()  # things the packing report should mention
    approval_channels: tuple[str, ...] = ()  # approvals needed, in order, before the gated steps run
    gate_all: bool = False  # True: every step (not only money) waits for the approvals (office orders)


# ---- time -----------------------------------------------------------------------------------------


BASE_OFFSET_H = {"Europe/Dublin": 0, "Europe/London": 0, "Europe/Lisbon": 0, "Atlantic/Canary": 0, "UTC": 0,
                 "Etc/UTC": 0, "GMT": 0, "Europe/Paris": 1, "Europe/Berlin": 1, "Europe/Madrid": 1,
                 "Europe/Amsterdam": 1, "Europe/Brussels": 1, "Europe/Rome": 1, "Europe/Warsaw": 1,
                 "Europe/Vienna": 1, "Europe/Stockholm": 1, "Europe/Copenhagen": 1, "Europe/Oslo": 1,
                 "Europe/Prague": 1, "Europe/Zurich": 1, "Europe/Athens": 2, "Europe/Helsinki": 2}


def _last_sunday(year: int, month: int) -> date:
    d = date(year, month + 1, 1) - timedelta(days=1) if month < 12 else date(year, 12, 31)
    return d - timedelta(days=(d.weekday() - 6) % 7)


class EuZone(tzinfo):
    """A European zone without a tz database (Windows has none built in): the base offset, plus an hour
    from the last Sunday of March to the last Sunday of October at 01:00 UTC (the EU rule, which Ireland
    and the UK follow). UTC-like names never shift."""

    def __init__(self, name: str, base_h: int):
        self.name, self.base = name, timedelta(hours=base_h)
        self.summer = name not in ("UTC", "Etc/UTC", "GMT")

    def _dst_utc(self, utc: datetime) -> timedelta:
        if not self.summer:
            return timedelta(0)
        start = datetime.combine(_last_sunday(utc.year, 3), time(1, 0))
        end = datetime.combine(_last_sunday(utc.year, 10), time(1, 0))
        return timedelta(hours=1) if start <= utc.replace(tzinfo=None) < end else timedelta(0)

    def utcoffset(self, dt: datetime | None) -> timedelta:
        if dt is None:
            return self.base
        return self.base + self._dst_utc(dt.replace(tzinfo=None) - self.base)

    def dst(self, dt: datetime | None) -> timedelta:
        return self.utcoffset(dt) - self.base

    def tzname(self, dt: datetime | None) -> str:
        return self.name

    def fromutc(self, dt: datetime) -> datetime:
        return dt + self.base + self._dst_utc(dt)


def zone(name: str | None, default: str = "Europe/Dublin") -> tzinfo:
    for candidate in (name or default, default):
        try:
            return ZoneInfo(candidate)
        except Exception:  # noqa: BLE001 - no tz database here, or an unknown name
            if candidate in BASE_OFFSET_H:
                return EuZone(candidate, BASE_OFFSET_H[candidate])
    return EuZone(default, BASE_OFFSET_H.get(default, 0))


def to_local(moment: datetime, tz: str) -> datetime:
    """A UTC (or aware) moment as naive local wall time in tz."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(zone(tz)).replace(tzinfo=None)


def day_index(text: Any) -> int | None:
    if isinstance(text, int):
        return text % 7
    word = str(text or "").strip().lower()
    for i, name in enumerate(DAYS):
        if word.startswith(name[:3]):
            return i
    return None


TIME = re.compile(r"(\d{1,2})[:.h](\d{2})")


def parse_clock(text: Any) -> time | None:
    match = TIME.search(str(text or ""))
    if not match:
        bare = re.search(r"\b(\d{1,2})\s*(am|pm)\b", str(text or ""), re.I)
        if not bare:
            return None
        hour = int(bare.group(1)) % 12 + (12 if bare.group(2).lower() == "pm" else 0)
        return time(hour, 0)
    hour, minute = int(match.group(1)), int(match.group(2))
    if re.search(r"pm", str(text), re.I) and hour < 12:
        hour += 12
    return time(hour % 24, minute)


def week_monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def format_week(d: date, sample: str | None) -> str:
    """The week containing d, written the way the world writes weeks (copied from a sample value)."""
    iso = d.isocalendar()
    if sample:
        if re.fullmatch(r"\d{4}-W\d{1,2}", sample):
            return f"{iso[0]}-W{iso[1]:02d}"
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", sample):
            return week_monday(d).isoformat()
        if re.fullmatch(r"W?\d{1,2}", sample):
            return f"{'W' if sample.startswith('W') else ''}{iso[1]}"
    return f"{iso[0]}-W{iso[1]:02d}"


def week_start(value: str) -> date | None:
    """The Monday of a week written as 2026-W52 or a date."""
    match = re.fullmatch(r"(\d{4})-W(\d{1,2})", value.strip())
    if match:
        return date.fromisocalendar(int(match.group(1)), int(match.group(2)), 1)
    try:
        return week_monday(date.fromisoformat(value.strip()[:10]))
    except ValueError:
        return None
