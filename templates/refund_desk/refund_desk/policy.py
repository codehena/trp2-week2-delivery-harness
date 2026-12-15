"""Policy as data. Each version is a set of parameters with the virtual time it takes effect.

A ticket is decided under the version in force when the ticket was opened, and keeps that version
for its whole life (approval decisions included), even if a newer process serves it.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class SeasonalWindow:
    """Orders delivered from (start_month, start_day) to (end_month, end_day), inclusive, any year."""

    start: tuple[int, int]
    end: tuple[int, int]
    days: int

    def covers(self, delivered: date) -> bool:
        return self.start <= (delivered.month, delivered.day) <= self.end


@dataclass(frozen=True)
class PolicyVersion:
    version: str
    effective_from: datetime | None = None  # None: in force from the start
    refund_window_days: int = 30  # R1
    seasonal_window: SeasonalWindow | None = None  # holiday change
    late_window_end_days: int = 60  # R2
    defect_cover_days: int = 365  # R3
    label_fee_cents: int = 800  # R5
    incomplete_deduction_pct: int = 15  # R7
    approval_limit_cents: int = 25000  # R10: strictly above needs approval
    late_credit_bonus_pct: int = 0  # holiday change: bonus on R2 credit, after the label fee
    repeat_returns_limit: int = 3  # R11: more than this many ...
    repeat_returns_days: int = 90  # ... in this many days
    approval_channel: str = "#refund-approvals"
    signature: str = "Halden Trail Support"
    notes: dict[str, str] = field(default_factory=dict)

    def window_days(self, delivered: date) -> int:
        if self.seasonal_window and self.seasonal_window.covers(delivered):
            return self.seasonal_window.days
        return self.refund_window_days

    def to_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["effective_from"] = self.effective_from.isoformat() if self.effective_from else None
        if self.seasonal_window:
            data["seasonal_window"] = {
                "start": list(self.seasonal_window.start),
                "end": list(self.seasonal_window.end),
                "days": self.seasonal_window.days,
            }
        return data

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> PolicyVersion:
        data = dict(data)
        if data.get("effective_from"):
            data["effective_from"] = parse_time(data["effective_from"])
        window = data.get("seasonal_window")
        if window:
            data["seasonal_window"] = SeasonalWindow(tuple(window["start"]), tuple(window["end"]), int(window["days"]))
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in data.items() if k in known})


def parse_time(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        return value
    text = value.strip().replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    return parsed


def parse_date(value: str | date | datetime) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return parse_time(value).date() if "T" in value or " " in value.strip() else date.fromisoformat(value.strip())


@dataclass(frozen=True)
class PolicyBook:
    versions: tuple[PolicyVersion, ...]

    def for_ticket(self, opened_at: datetime) -> PolicyVersion:
        """The newest version whose effective_from is at or before the ticket's opening time."""
        chosen = self.versions[0]
        for version in self.versions:
            if version.effective_from is None or _cmp_time(version.effective_from) <= _cmp_time(opened_at):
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
        versions.sort(key=lambda v: (v.effective_from is not None, _cmp_time(v.effective_from) if v.effective_from else 0))
        return cls(tuple(versions))

    @classmethod
    def load(cls, path: Path) -> PolicyBook:
        return cls.from_json(json.loads(path.read_text(encoding="utf-8")))


def _cmp_time(value: datetime) -> float:
    """Compare naive and aware datetimes alike; naive ones are taken as UTC."""
    from datetime import timezone

    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.timestamp()


HALDEN_V1 = PolicyVersion(version="policy-v1")


def halden_holiday(effective_from: datetime) -> PolicyVersion:
    """The change order from the brief, as data."""
    return replace(
        HALDEN_V1,
        version="policy-v2-holiday",
        effective_from=effective_from,
        seasonal_window=SeasonalWindow((11, 15), (12, 31), 45),
        late_credit_bonus_pct=10,
        approval_limit_cents=15000,
    )
