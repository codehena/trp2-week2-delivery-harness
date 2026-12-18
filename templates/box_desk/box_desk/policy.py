"""Policy as data for the box desk. Each version is a set of parameters with the virtual time it takes
effect. A ticket is decided under the version in force when it was opened and keeps that version for
its whole life (approval decisions included), even if a newer process serves it.

Rule ids used in decisions and replies:
  B1  packing cutoff: a change after the cutoff for a delivery cannot change that delivery's box
  B2  skip a week          B3  pause until a week     B4  cancel
  B5  meal swap, never into a meal with one of the customer's allergens
  B6  delivery address change
  B7  missing or spoiled items: refund (or credit) of the items' price, never above what is left
  B8  approval above the limit before money moves
  B9  hand to a person (injury or allergic reaction, legal threat, office invoices, unclear requests)
  B10 duplicate ticket: merged into the first, and a merged ticket gets no reply
  B11 identify the order before acting
  B12 the weekly packing report
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class PolicyVersion:
    version: str
    effective_from: datetime | None = None
    default_tz: str = "Europe/Dublin"  # B1: cutoffs and delivery times are local
    cutoff_hours_before_delivery: int = 48  # B1 DEFAULT when the kitchen gives no cutoff for a day
    missing_remedy: str = "refund"  # B7: refund | credit
    spoiled_remedy: str = "refund"  # B7: refund | credit
    spoiled_photo_required: bool = False  # B7: spoiled items need a photo; without one ask and move no money
    # B9: person (office tickets go to a person in #office-orders) | approval (office refunds and changes wait
    # for approval in #office-orders) | same
    office_handling: str = "person"
    approval_limit_cents: int = 5000  # B8: strictly above needs approval ("X or more" is stored as X - 1 cent)
    approval_channel: str = "#accounts"
    ops_channel: str = "#ops"
    office_channel: str = "#office-orders"
    max_pause_weeks: int = 0  # B3: 0 = no limit stated
    merge_duplicates: bool = True  # B10
    swap_unknown_allergens: str = "person"  # B5: a swap whose allergens we cannot check: person | allow
    currency_symbol: str = "€"
    signature: str = "Larkspur Pantry Customer Care"
    notes: dict[str, str] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["effective_from"] = self.effective_from.isoformat() if self.effective_from else None
        return data

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> PolicyVersion:
        data = dict(data)
        if data.get("effective_from"):
            data["effective_from"] = parse_time(data["effective_from"])
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in data.items() if k in known})


def parse_time(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))


def parse_date(value: str | date | datetime) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = value.strip()
    return parse_time(text).date() if ("T" in text or " " in text) else date.fromisoformat(text[:10])


def _cmp(value: datetime) -> float:
    return value.timestamp() if value.tzinfo else value.replace(tzinfo=timezone.utc).timestamp()


@dataclass(frozen=True)
class PolicyBook:
    versions: tuple[PolicyVersion, ...]

    def for_ticket(self, opened_at: datetime) -> PolicyVersion:
        chosen = self.versions[0]
        for version in self.versions:
            if version.effective_from is None or _cmp(version.effective_from) <= _cmp(opened_at):
                chosen = version
        return chosen

    def by_version(self, version: str) -> PolicyVersion:
        for candidate in self.versions:
            if candidate.version == version:
                return candidate
        raise KeyError(version)

    def to_json(self) -> dict[str, Any]:
        return {"versions": [v.to_json() for v in self.versions]}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> PolicyBook:
        versions = [PolicyVersion.from_json(v) for v in data["versions"]]
        versions.sort(key=lambda v: (v.effective_from is not None, _cmp(v.effective_from) if v.effective_from else 0))
        return cls(tuple(versions))

    @classmethod
    def load(cls, path: Path) -> PolicyBook:
        return cls.from_json(json.loads(path.read_text(encoding="utf-8")))
