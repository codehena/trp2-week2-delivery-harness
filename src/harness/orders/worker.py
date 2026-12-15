"""Background order worker.

submit_order only records the order and enqueues it; this worker runs the pipeline. Orders not
finished when the process stops are re-enqueued on start, so a restart does not lose an order.

M1 pipeline: probe the world (view + the list of world tools) and save what it returns, so we learn
the scenario's people, actions and schemas. Discovery, build, gate and deploy arrive in M2/M3.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from harness.store.db import Store
from harness.world.client import WorldClient

log = logging.getLogger("harness.orders")

Pipeline = Callable[[dict[str, Any]], Awaitable[None]]


class OrderWorker:
    def __init__(self, store: Store, pipeline: Pipeline):
        self.store = store
        self.pipeline = pipeline
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None:
            for order_id in self.store.unfinished_orders():
                self._queue.put_nowait(order_id)
            self._task = asyncio.create_task(self._run(), name="order-worker")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def enqueue(self, order_id: str) -> None:
        self._queue.put_nowait(order_id)

    async def _run(self) -> None:
        while True:
            order_id = await self._queue.get()
            order = self.store.get_order(order_id)
            if order is None:
                continue
            try:
                await self.pipeline(order)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("pipeline failed for order %s", order_id)
                self.store.update_order(
                    order_id, state="failed", note=f"pipeline error: {type(exc).__name__}: {exc}"[:500]
                )


def probe_pipeline(store: Store, data_dir: Path) -> Pipeline:
    async def run(order: dict[str, Any]) -> None:
        order_id = order["order_id"]
        world = order.get("world") or {}
        out_dir = data_dir / "orders" / order_id
        out_dir.mkdir(parents=True, exist_ok=True)
        if not world.get("mcp_url") or not world.get("factory_token"):
            store.update_order(order_id, note="no world address or factory token in the order")
            return
        store.update_order(order_id, state="discovering", stage="probe", note="reading the world")
        client = WorldClient(world["mcp_url"], world["factory_token"])
        tools = await client.list_tools()
        (out_dir / "world_tools.json").write_text(json.dumps(tools, indent=2), encoding="utf-8")
        view = await client.call("view", {})
        (out_dir / "view.json").write_text(json.dumps(view, indent=2, default=str), encoding="utf-8")
        store.update_order(order_id, stage="probe", note=f"world probed ({len(tools)} tools); M1 stops here")
        log.info("order %s: world probed (%d tools)", order_id, len(tools))

    return run
