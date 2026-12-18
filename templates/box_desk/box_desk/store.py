"""The box desk's own state (SQLite): tickets and their pinned decisions, completed side-effect steps, seen
events, the changes and exceptions the packing report summarises, and the extraction cache.

A decision is stored before anything is executed, so a retry or a restart re-runs the same steps with the
same idempotency keys instead of deciding again from facts our own changes have moved.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from box_desk.model import Decision, Step

SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
    ticket_id   TEXT PRIMARY KEY,
    request_key TEXT,                   -- customer + order + what was asked: finds duplicate tickets
    order_id    TEXT,
    policy_version TEXT,
    decision_json TEXT,
    context_json TEXT,
    state       TEXT NOT NULL,          -- deciding, awaiting_approval, retrying, done, merged, needs_person
    status      TEXT,
    summary     TEXT,
    approval_id TEXT,
    merged_into TEXT,
    virtual_now TEXT,
    updated_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS tickets_rk ON tickets(request_key);
CREATE TABLE IF NOT EXISTS steps (
    step_key    TEXT PRIMARY KEY,
    ticket_id   TEXT,
    result_json TEXT,
    done_at     REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    event_id    TEXT PRIMARY KEY,
    result_json TEXT,
    seen_at     REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS changes (
    change_key  TEXT PRIMARY KEY,       -- the step's idempotency key, or an exception's key
    week        TEXT,
    kind        TEXT,                   -- skip, pause, cancel, swap, address, refund, credit, exception
    ref         TEXT,                   -- subscription or order
    ticket_id   TEXT,
    label       TEXT,
    at          REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS cache (
    key         TEXT PRIMARY KEY,
    value_json  TEXT NOT NULL
);
"""


def decision_to_json(decision: Decision) -> str:
    return json.dumps(asdict(decision), sort_keys=True)


def decision_from_json(text: str) -> Decision:
    data = json.loads(text)
    data["steps"] = tuple(Step(**{**s, "rules": tuple(s["rules"])}) for s in data["steps"])
    for key in ("rules", "lines", "exceptions", "approval_channels"):
        data[key] = tuple(data.get(key) or ())
    return Decision(**data)


class AppStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)

    def _one(self, sql: str, args: tuple = ()) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(sql, args).fetchone()
        return dict(row) if row else None

    def _all(self, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args).fetchall()]

    def _exec(self, sql: str, args: tuple = ()) -> None:
        with self._lock:
            self._db.execute(sql, args)

    # tickets
    def ticket(self, ticket_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,))

    def first_with_request(self, request_key: str, exclude: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM tickets WHERE request_key = ? AND ticket_id != ? AND state != 'merged' "
            "AND decision_json IS NOT NULL ORDER BY updated_at LIMIT 1", (request_key, exclude))

    def approval_key(self, ticket_id: str, approval_id: str) -> str | None:
        """The approval request (step key) that returned this approval id."""
        for row in self._all("SELECT step_key, result_json FROM steps WHERE ticket_id = ? AND step_key LIKE "
                             "'approval:%'", (ticket_id,)):
            try:
                value = json.loads(row["result_json"]) if row["result_json"] else None
            except ValueError:
                value = row["result_json"]
            if str(value) == approval_id:
                return row["step_key"]
        return None

    def latest_ungranted_approval(self, ticket_id: str) -> str | None:
        rows = self._all("SELECT step_key FROM steps WHERE ticket_id = ? AND step_key LIKE 'approval:%' "
                         "ORDER BY done_at", (ticket_id,))
        pending = [r["step_key"] for r in rows if not self.step_done(f"granted:{r['step_key']}")]
        return pending[-1] if pending else None

    def ticket_by_approval(self, approval_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM tickets WHERE approval_id = ?", (approval_id,))

    def save_ticket(self, ticket_id: str, **fields: Any) -> None:
        if "decision" in fields:
            decision = fields.pop("decision")
            fields["decision_json"] = decision_to_json(decision) if decision else None
        fields["updated_at"] = time.time()
        if self.ticket(ticket_id) is None:
            fields.setdefault("state", "deciding")
            cols = ["ticket_id", *fields]
            self._exec(f"INSERT INTO tickets ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                       (ticket_id, *fields.values()))
        else:
            sets = ", ".join(f"{k} = ?" for k in fields)
            self._exec(f"UPDATE tickets SET {sets} WHERE ticket_id = ?", (*fields.values(), ticket_id))

    def tickets_in_state(self, state: str) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM tickets WHERE state = ? ORDER BY updated_at", (state,))

    # steps
    def step_done(self, key: str) -> bool:
        return self._one("SELECT 1 AS x FROM steps WHERE step_key = ?", (key,)) is not None

    def step_result(self, key: str) -> Any:
        row = self._one("SELECT result_json FROM steps WHERE step_key = ?", (key,))
        return json.loads(row["result_json"]) if row and row["result_json"] else None

    def mark_step(self, key: str, ticket_id: str, result: Any) -> None:
        self._exec("INSERT OR IGNORE INTO steps (step_key, ticket_id, result_json, done_at) VALUES (?, ?, ?, ?)",
                   (key, ticket_id, json.dumps(result, default=str), time.time()))

    # events
    def event(self, event_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT result_json FROM events WHERE event_id = ?", (event_id,))
        return json.loads(row["result_json"]) if row else None

    def save_event(self, event_id: str, result: dict[str, Any]) -> None:
        self._exec("INSERT OR IGNORE INTO events (event_id, result_json, seen_at) VALUES (?, ?, ?)",
                   (event_id, json.dumps(result), time.time()))

    # changes for the packing report
    def record_change(self, key: str, week: str | None, kind: str, ref: str, ticket_id: str, label: str) -> None:
        self._exec("INSERT OR IGNORE INTO changes (change_key, week, kind, ref, ticket_id, label, at) "
                   "VALUES (?, ?, ?, ?, ?, ?, ?)", (key, week, kind, ref, ticket_id, label, time.time()))

    def changes(self) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM changes ORDER BY at")

    # cache
    def get(self, key: str) -> Any:
        row = self._one("SELECT value_json FROM cache WHERE key = ?", (key,))
        return json.loads(row["value_json"]) if row else None

    def put(self, key: str, value: Any) -> None:
        self._exec("INSERT OR REPLACE INTO cache (key, value_json) VALUES (?, ?)", (key, json.dumps(value)))
