"""The app's own state (SQLite): tickets and their pinned decisions, completed side-effect steps,
pending approvals, seen events and the extraction cache.

A decision is stored before anything is executed, so a retry or a restart re-runs the same steps
with the same idempotency keys instead of deciding again from facts our own refund has changed.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from refund_desk.model import Decision, LineOutcome

SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
    ticket_id   TEXT PRIMARY KEY,
    fingerprint TEXT,
    order_id    TEXT,
    policy_version TEXT,
    decision_json TEXT,
    context_json TEXT,
    state       TEXT NOT NULL,          -- deciding, awaiting_approval, retrying, done
    status      TEXT,                   -- what the delivery was answered with: handled / deferred / rejected
    summary     TEXT,
    approval_id TEXT,
    virtual_now TEXT,
    updated_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS tickets_fp ON tickets(fingerprint);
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
CREATE TABLE IF NOT EXISTS cache (
    key         TEXT PRIMARY KEY,
    value_json  TEXT NOT NULL
);
"""


def decision_to_json(decision: Decision) -> str:
    return json.dumps(asdict(decision), sort_keys=True)


def decision_from_json(text: str) -> Decision:
    data = json.loads(text)
    data["lines"] = tuple(LineOutcome(**{**line, "rules": tuple(line["rules"])}) for line in data["lines"])
    for key in ("rules", "replacement_line_ids"):
        data[key] = tuple(data[key])
    for key in ("refund_allocation", "credit_allocation", "replacement_allocation"):
        data[key] = tuple((a, int(b)) for a, b in data[key])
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

    def _exec(self, sql: str, args: tuple = ()) -> None:
        with self._lock:
            self._db.execute(sql, args)

    # tickets
    def ticket(self, ticket_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,))

    def ticket_by_fingerprint(self, fingerprint: str, exclude: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM tickets WHERE fingerprint = ? AND ticket_id != ? AND decision_json IS NOT NULL "
            "ORDER BY updated_at LIMIT 1",
            (fingerprint, exclude),
        )

    def ticket_by_approval(self, approval_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM tickets WHERE approval_id = ?", (approval_id,))

    def save_ticket(self, ticket_id: str, **fields: Any) -> None:
        if "decision" in fields:
            decision = fields.pop("decision")
            fields["decision_json"] = decision_to_json(decision) if decision else None
        fields["updated_at"] = time.time()
        existing = self.ticket(ticket_id)
        if existing is None:
            fields.setdefault("state", "deciding")
            cols = ["ticket_id", *fields]
            self._exec(
                f"INSERT INTO tickets ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                (ticket_id, *fields.values()),
            )
        else:
            sets = ", ".join(f"{k} = ?" for k in fields)
            self._exec(f"UPDATE tickets SET {sets} WHERE ticket_id = ?", (*fields.values(), ticket_id))

    def tickets_in_state(self, state: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM tickets WHERE state = ? ORDER BY updated_at", (state,)).fetchall()
        return [dict(r) for r in rows]

    # steps (exactly-once bookkeeping on our side; the world also dedupes by idempotency key)
    def step_done(self, key: str) -> bool:
        return self._one("SELECT 1 AS x FROM steps WHERE step_key = ?", (key,)) is not None

    def step_result(self, key: str) -> Any:
        row = self._one("SELECT result_json FROM steps WHERE step_key = ?", (key,))
        return json.loads(row["result_json"]) if row and row["result_json"] else None

    def mark_step(self, key: str, ticket_id: str, result: Any) -> None:
        self._exec(
            "INSERT OR IGNORE INTO steps (step_key, ticket_id, result_json, done_at) VALUES (?, ?, ?, ?)",
            (key, ticket_id, json.dumps(result, default=str), time.time()),
        )

    # events
    def event(self, event_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT result_json FROM events WHERE event_id = ?", (event_id,))
        return json.loads(row["result_json"]) if row else None

    def save_event(self, event_id: str, result: dict[str, Any]) -> None:
        self._exec(
            "INSERT OR IGNORE INTO events (event_id, result_json, seen_at) VALUES (?, ?, ?)",
            (event_id, json.dumps(result), time.time()),
        )

    # cache (extraction)
    def get(self, key: str) -> Any:
        row = self._one("SELECT value_json FROM cache WHERE key = ?", (key,))
        return json.loads(row["value_json"]) if row else None

    def put(self, key: str, value: Any) -> None:
        self._exec("INSERT OR REPLACE INTO cache (key, value_json) VALUES (?, ?)", (key, json.dumps(value)))
