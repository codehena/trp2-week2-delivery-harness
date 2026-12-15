"""SQLite store: orders, deliveries and products.

One connection guarded by a lock; every operation is a short transaction, so calling it from the
event loop is fine. WAL mode keeps readers from blocking the writer. The store is the single source
for dedupe (order_id, request_id) and for the files generated later (deliveries/, RELEASES.md).
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    order_id        TEXT PRIMARY KEY,
    run_id          TEXT,
    kind            TEXT NOT NULL,
    product_id      TEXT NOT NULL,
    client_name     TEXT,
    request_text    TEXT,
    world_json      TEXT,
    model_gateway_json TEXT,
    virtual_now     TEXT,
    state           TEXT NOT NULL,
    stage           TEXT,
    note            TEXT,
    release_json    TEXT,
    accepted_json   TEXT NOT NULL,
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS deliveries (
    request_id      TEXT PRIMARY KEY,
    product_id      TEXT,
    kind            TEXT,
    virtual_now     TEXT,
    payload_json    TEXT,
    status          TEXT,
    served_by_version TEXT,
    summary         TEXT,
    response_json   TEXT,
    received_at     REAL NOT NULL,
    answered_at     REAL,
    repeat_count    INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS products (
    product_id      TEXT PRIMARY KEY,
    client_name     TEXT,
    run_id          TEXT,
    live_version    TEXT,
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL
);
"""

ORDER_STATES = ("queued", "discovering", "building", "testing", "deploying", "live", "failed")


def _dumps(value: Any) -> str | None:
    return None if value is None else json.dumps(value, sort_keys=True, default=str)


def _same_run(stored: str | None, incoming: str | None) -> bool:
    return not stored or not incoming or stored == incoming


def _loads(value: str | None) -> Any:
    return None if value is None else json.loads(value)


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---- orders -------------------------------------------------------------------------------

    def insert_order_once(self, order: dict[str, Any], accepted: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        """Insert the order unless its order_id exists. Returns (created, stored acceptance)."""
        now = time.time()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT accepted_json, run_id FROM orders WHERE order_id = ?", (order["order_id"],)
                ).fetchone()
                if row is not None and _same_run(row["run_id"], order.get("run_id")):
                    self._conn.execute("COMMIT")
                    return False, _loads(row["accepted_json"])
                if row is not None:
                    # Scenarios reuse order ids across runs: a new run's order is a new order.
                    self._conn.execute(
                        "UPDATE orders SET order_id = order_id || '@' || COALESCE(run_id, 'earlier') WHERE order_id = ?",
                        (order["order_id"],),
                    )
                self._conn.execute(
                    """INSERT INTO orders (order_id, run_id, kind, product_id, client_name, request_text,
                       world_json, model_gateway_json, virtual_now, state, stage, note, release_json,
                       accepted_json, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', NULL, ?, NULL, ?, ?, ?)""",
                    (
                        order["order_id"],
                        order.get("run_id"),
                        order["kind"],
                        order["product_id"],
                        order.get("client_name"),
                        order.get("request_text"),
                        _dumps(order.get("world")),
                        _dumps(order.get("model_gateway")),
                        order.get("virtual_now"),
                        "accepted, waiting for the pipeline",
                        _dumps(accepted),
                        now,
                        now,
                    ),
                )
                self._conn.execute("COMMIT")
                return True, accepted
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if row is None:
            return None
        order = dict(row)
        for key in ("world_json", "model_gateway_json", "release_json", "accepted_json"):
            order[key.removesuffix("_json")] = _loads(order.pop(key))
        return order

    def product_for_run(self, run_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT product_id FROM orders WHERE run_id = ? ORDER BY kind = 'new_product' DESC, rowid DESC LIMIT 1",
                (run_id,),
            ).fetchone()
        return row[0] if row else None

    def worlds_for_product(self, product_id: str) -> list[dict[str, Any]]:
        """World objects of this product's orders, newest first (for per-run webhook secrets)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT world_json FROM orders WHERE product_id = ? ORDER BY rowid DESC", (product_id,)
            ).fetchall()
        return [w for (raw,) in rows if (w := _loads(raw))]

    def update_order(
        self,
        order_id: str,
        *,
        state: str | None = None,
        stage: str | None = None,
        note: str | None = None,
        release: dict[str, Any] | None = None,
    ) -> None:
        if state is not None and state not in ORDER_STATES:
            raise ValueError(f"unknown order state {state!r}")
        sets, args = ["updated_at = ?"], [time.time()]
        for column, value in (("state", state), ("stage", stage), ("note", note)):
            if value is not None:
                sets.append(f"{column} = ?")
                args.append(value)
        if release is not None:
            sets.append("release_json = ?")
            args.append(_dumps(release))
        with self._lock:
            self._conn.execute(f"UPDATE orders SET {', '.join(sets)} WHERE order_id = ?", (*args, order_id))

    def unfinished_orders(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT order_id FROM orders WHERE state NOT IN ('live', 'failed') ORDER BY created_at"
            ).fetchall()
        return [row["order_id"] for row in rows]

    # ---- products -----------------------------------------------------------------------------

    def ensure_product(self, product_id: str, client_name: str | None, run_id: str | None) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """INSERT OR IGNORE INTO products (product_id, client_name, run_id, live_version, created_at, updated_at)
                   VALUES (?, ?, ?, NULL, ?, ?)""",
                (product_id, client_name, run_id, now, now),
            )

    def set_live_version(self, product_id: str, version: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE products SET live_version = ?, updated_at = ? WHERE product_id = ?",
                (version, time.time(), product_id),
            )

    def live_products(self) -> list[tuple[str, str, dict[str, Any] | None]]:
        """(product_id, live_version, latest order for it) for every product with a live version."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT product_id, live_version FROM products WHERE live_version IS NOT NULL"
            ).fetchall()
            out = []
            for row in rows:
                latest = self._conn.execute(
                    "SELECT order_id FROM orders WHERE product_id = ? ORDER BY created_at DESC LIMIT 1",
                    (row["product_id"],),
                ).fetchone()
                out.append((row["product_id"], row["live_version"], latest["order_id"] if latest else None))
        return [(pid, version, self.get_order(oid) if oid else None) for pid, version, oid in out]

    def product_exists(self, product_id: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT 1 FROM products WHERE product_id = ?", (product_id,)).fetchone()
        return row is not None

    # ---- deliveries ---------------------------------------------------------------------------

    def claim_delivery(self, request_id: str, record: dict[str, Any]) -> tuple[bool, dict[str, Any] | None]:
        """Claim request_id for processing.

        Returns (claimed, stored_response). claimed=False means the id was seen before; the stored
        response is then the first answer (None while the first call is still in flight).
        """
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT response_json, product_id FROM deliveries WHERE request_id = ?", (request_id,)
                ).fetchone()
                if row is not None and row["product_id"] != record.get("product_id"):
                    # The same request id from an earlier run (another product): set the old one aside.
                    self._conn.execute(
                        "UPDATE deliveries SET request_id = request_id || '@' || COALESCE(product_id, 'earlier') "
                        "WHERE request_id = ?",
                        (request_id,),
                    )
                    row = None
                if row is not None:
                    self._conn.execute(
                        "UPDATE deliveries SET repeat_count = repeat_count + 1 WHERE request_id = ?", (request_id,)
                    )
                    self._conn.execute("COMMIT")
                    return False, _loads(row["response_json"])
                self._conn.execute(
                    """INSERT INTO deliveries (request_id, product_id, kind, virtual_now, payload_json, received_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        request_id,
                        record.get("product_id"),
                        record.get("kind"),
                        record.get("virtual_now"),
                        _dumps(record.get("payload")),
                        time.time(),
                    ),
                )
                self._conn.execute("COMMIT")
                return True, None
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def finish_delivery(self, request_id: str, response: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """UPDATE deliveries SET status = ?, served_by_version = ?, summary = ?, response_json = ?,
                   answered_at = ? WHERE request_id = ? AND response_json IS NULL""",
                (
                    response.get("status"),
                    response.get("served_by_version"),
                    response.get("summary"),
                    _dumps(response),
                    time.time(),
                    request_id,
                ),
            )

    def get_delivery(self, request_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM deliveries WHERE request_id = ?", (request_id,)).fetchone()
        if row is None:
            return None
        delivery = dict(row)
        delivery["payload"] = _loads(delivery.pop("payload_json"))
        delivery["response"] = _loads(delivery.pop("response_json"))
        return delivery

    def unanswered_deliveries(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute("SELECT request_id FROM deliveries WHERE response_json IS NULL").fetchall()
        return [row["request_id"] for row in rows]
