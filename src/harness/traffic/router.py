"""The traffic channel: deliver calls go to the product's live version, exactly once per request_id.

Rules:
- A request_id seen before returns the first stored answer and changes nothing.
- A request_id still being processed (e.g. Sim Hours retried after a timeout) waits for the same
  in-flight result instead of running a second time.
- An answer is always returned before the deadline: if the version has not finished by then,
  the answer is `deferred` and the work completes in the background.
- Every answer records the version that served it.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from harness.store.db import Store

log = logging.getLogger("harness.traffic")

Handler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]

# When the caller must have its answer (epoch seconds). The relay sets it from the item's deadline_ms minus a
# margin: Sim Hours' 60 s clock starts when it sends the item, not when we receive it, and the reply call itself
# can be slow when the platform is loaded (Larkspur run 2: 95 replies expired).
REPLY_BY: contextvars.ContextVar[float | None] = contextvars.ContextVar("reply_by", default=None)


@dataclass(frozen=True)
class LiveTarget:
    version: str
    handler: Handler


class VersionRegistry:
    """Which version of each product is live. The switch is one assignment, so it is atomic."""

    def __init__(self) -> None:
        self._live: dict[str, LiveTarget] = {}

    def set_live(self, product_id: str, target: LiveTarget) -> LiveTarget | None:
        previous = self._live.get(product_id)
        self._live[product_id] = target
        return previous

    def live(self, product_id: str) -> LiveTarget | None:
        return self._live.get(product_id)


class DeliveryRouter:
    def __init__(self, store: Store, registry: VersionRegistry, *, deadline_s: float, safety_margin_s: float):
        self.store = store
        self.registry = registry
        self.deadline_s = deadline_s
        self.safety_margin_s = safety_margin_s
        self._in_flight: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._background: set[asyncio.Task[Any]] = set()

    async def deliver(self, delivery: dict[str, Any]) -> dict[str, Any]:
        request_id = delivery["request_id"]

        flight = f"{delivery.get('product_id')}\x00{request_id}"
        waiting = self._in_flight.get(flight)
        if waiting is not None:
            return await asyncio.shield(waiting)

        claimed, stored = self.store.claim_delivery(request_id, delivery)
        if not claimed:
            if stored is not None:
                return stored
            # Claimed by a previous process that died before answering (restart mid-request).
            # Answer once from here; finish_delivery keeps whichever answer was stored first.
            log.warning("request %s was claimed but never answered; answering now", request_id)

        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._in_flight[flight] = future
        try:
            response = await self._serve(delivery)
            self.store.finish_delivery(request_id, response)
            stored_now = self.store.get_delivery(request_id)
            final = stored_now["response"] if stored_now and stored_now["response"] else response
            future.set_result(final)
            return final
        except BaseException as exc:
            if not future.done():
                future.set_exception(exc)
                future.exception()  # mark retrieved so asyncio does not warn
            raise
        finally:
            self._in_flight.pop(flight, None)

    async def _serve(self, delivery: dict[str, Any]) -> dict[str, Any]:
        request_id = delivery["request_id"]
        target = self.registry.live(delivery.get("product_id") or "")
        if target is None:
            return {
                "request_id": request_id,
                "status": "rejected",
                "served_by_version": None,
                "summary": f"no live version for product {delivery.get('product_id')!r}",
            }

        task = asyncio.create_task(target.handler(delivery))
        budget = max(1.0, self.deadline_s - self.safety_margin_s)
        reply_by = REPLY_BY.get()
        if reply_by is not None:
            budget = max(1.0, min(budget, reply_by - time.time()))
        try:
            result = await asyncio.wait_for(asyncio.shield(task), timeout=budget)
        except TimeoutError:
            self._background.add(task)
            task.add_done_callback(self._background.discard)
            return {
                "request_id": request_id,
                "status": "deferred",
                "served_by_version": target.version,
                "summary": "accepted; still working, will finish in the background",
            }
        except Exception as exc:  # the app failed: answer, never hang
            log.exception("version %s failed on %s", target.version, request_id)
            return {
                "request_id": request_id,
                "status": "rejected",
                "served_by_version": target.version,
                "summary": f"app error: {type(exc).__name__}",
            }
        return {
            "request_id": request_id,
            "status": result.get("status", "handled"),
            "served_by_version": target.version,
            "summary": result.get("summary", ""),
        }
