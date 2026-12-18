"""Relay transport: the harness reaches out to Sim Hours instead of Sim Hours calling in.

For a laptop behind NAT: no public URL, no tunnel, no signatures. The harness connects to
https://<sim hours>/api/mcp/relay (Streamable HTTP MCP) with Authorization: Bearer <swrelay.v1...> and
runs a few pollers, each looping:

    endpoint_inbox_next(wait_s=15) -> endpoint_inbox_ack(message_id) | handle -> endpoint_reply
    (the ack is sent first, but handling does not wait for its answer)

Item kinds: call (one of our four tools), health and probe (answered with describe), webhook (a world
event for a product's app, e.g. approval.decided). Unacknowledged items come back after 30 s with the
same message_id; the tools are idempotent on order_id / request_id, and webhooks on their id.

Sim Hours' guide names the item kinds but not every field, so items are read leniently and every raw
item is logged (secrets redacted) to <data_dir>/logs/relay.jsonl for checking the shapes.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import time
from typing import TYPE_CHECKING, Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver.exceptions import ToolError

from harness.config import Settings
from harness.traffic.router import REPLY_BY

if TYPE_CHECKING:
    from harness.frontdoor.app import FrontDoor

log = logging.getLogger("harness.relay")

CONTRACT_TOOLS = ("describe", "submit_order", "order_status", "deliver")
MAX_OUTPUT_BYTES = 64 * 1024
# Seconds before an item's deadline by which the answer is decided: room for the endpoint_reply call, which
# took several seconds while Sim Hours was loaded.
REPLY_MARGIN_S = 12.0


def reply_by(item: dict[str, Any]) -> float | None:
    """The time (epoch seconds) to have an answer for an item, from its deadline_ms or deadline."""
    deadline_ms = item.get("deadline_ms") if isinstance(item, dict) else None
    if isinstance(deadline_ms, int | float) and deadline_ms > 0:
        return deadline_ms / 1000 - REPLY_MARGIN_S
    deadline = item.get("deadline") if isinstance(item, dict) else None
    if isinstance(deadline, str) and deadline:
        from datetime import datetime

        with contextlib.suppress(ValueError):
            return datetime.fromisoformat(deadline.replace("Z", "+00:00")).timestamp() - REPLY_MARGIN_S
    return None


def _first(item: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if isinstance(item, dict) and item.get(key) not in (None, ""):
            return item[key]
    return None


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip().startswith("{"):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def read_call(item: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
    """Find (tool name, arguments) in a call item, whichever of the likely shapes it uses."""
    candidates = [item]
    for key in ("call", "request", "payload", "body", "message", "params", "input"):
        nested = _as_dict(item.get(key))
        if nested:
            candidates.append(nested)
            params = _as_dict(nested.get("params"))
            if params:
                candidates.append(params)
    for candidate in candidates:
        name = _first(candidate, "tool", "name", "tool_name")
        if isinstance(name, dict):
            name = _first(name, "name")
        method = candidate.get("method")
        if name is None and isinstance(method, str) and method in (*CONTRACT_TOOLS, "initialize", "tools/list"):
            name = method
        if isinstance(name, str) and name:
            arguments = _as_dict(_first(candidate, "arguments", "args", "input", "params")) or {}
            return name, arguments
    return None, {}


class RelayLoop:
    def __init__(self, door: FrontDoor, settings: Settings):
        self.door = door
        self.settings = settings
        self._task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()
        self.log_path = settings.log_dir / "relay.jsonl"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.handled = 0
        self._tasks: set[asyncio.Task[Any]] = set()
        self.wait_s = int(getattr(settings, "relay_wait_s", 15) or 15)
        self._replies: Client | None = None  # the live connection's reply session (None while reconnecting)

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="relay")

    async def stop(self) -> None:
        self._stopping.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    # ---- connection ---------------------------------------------------------------------------

    async def _run(self) -> None:
        backoff = 1.0
        while not self._stopping.is_set():
            try:
                headers = {"Authorization": f"Bearer {self.settings.relay_key}"}
                async with contextlib.AsyncExitStack() as stack:
                    http = await stack.enter_async_context(
                        httpx2.AsyncClient(headers=headers, timeout=httpx2.Timeout(60.0, connect=15.0))
                    )

                    async def session() -> Client:
                        return await stack.enter_async_context(
                            Client(streamable_http_client(self.settings.relay_url, http_client=http),
                                   read_timeout_seconds=60)
                        )

                    # One session per poller and one for replies: a reply must never queue behind another
                    # poller's long poll on a shared session (that cost a 5 s health check 10 s).
                    replies = await session()
                    self._replies = replies
                    poll_sessions = [await session() for _ in range(self.settings.relay_pollers)]
                    log.info("relay connected: %s (%d pollers)", self.settings.relay_url, len(poll_sessions))
                    self._write("connected", {"pollers": len(poll_sessions), "wait_s": self.wait_s})
                    backoff = 1.0
                    pollers = [
                        asyncio.create_task(self._poll(poll, replies, n)) for n, poll in enumerate(poll_sessions)
                    ]
                    try:
                        done, _ = await asyncio.wait(pollers, return_when=asyncio.FIRST_EXCEPTION)
                        for task in done:
                            task.result()
                    finally:
                        self._replies = None
                        for task in pollers:
                            task.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reconnect on anything
                while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
                    exc = exc.exceptions[0]  # show the real cause, not "unhandled errors in a TaskGroup"
                log.warning("relay connection lost (%s: %s); reconnecting in %.0fs", type(exc).__name__, exc, backoff)
                self._write("connection_error", {"error": f"{type(exc).__name__}: {exc}"})
                try:
                    await asyncio.wait_for(self._stopping.wait(), timeout=backoff)
                except TimeoutError:
                    pass
                backoff = min(backoff * 2, 30.0)

    async def _poll(self, poll: Client, replies: Client, n: int) -> None:
        await asyncio.sleep(n * 0.5)  # stagger the pollers
        while not self._stopping.is_set():
            result = await poll.call_tool("endpoint_inbox_next", {"wait_s": self.wait_s})
            data = _payload(result)
            if getattr(result, "is_error", False):
                if "relay_too_many_polls" in json.dumps(data, default=str):
                    # Polls from before a restart still count until they time out: this poller waits
                    # its turn instead of tearing down the connection (which would leave more behind).
                    self._write("poll_waiting", {"poller": n, "reason": "relay_too_many_polls"})
                    await asyncio.sleep(3 + random.random() * 3)
                    continue
                raise RuntimeError(f"endpoint_inbox_next failed: {data}")
            item = data.get("item") if isinstance(data, dict) else None
            if not item:
                continue
            message_id = str(_first(item, "message_id", "id") or "")
            self._write("item", item)
            # The ack goes out first, but the reply does not wait for its answer: with Sim Hours taking
            # 2-3 s per call, ack-then-reply in series missed the 5 s health deadline.
            if message_id:
                self._spawn(self._ack(poll, message_id))
            # Handle in the background so a slow delivery does not stop this poller taking the next item.
            self._spawn(self._handle_and_reply(replies, message_id, item))

    def _spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _ack(self, poll: Client, message_id: str) -> None:
        try:
            await poll.call_tool("endpoint_inbox_ack", {"message_id": message_id})
        except Exception as exc:  # noqa: BLE001 - an unacked item is only re-offered; its reply still counts
            self._write("ack_failed", {"message_id": message_id, "error": f"{type(exc).__name__}: {exc}"[:300]})

    # ---- one item -----------------------------------------------------------------------------

    async def _handle_and_reply(self, client: Client, message_id: str, item: dict[str, Any]) -> None:
        started = time.time()
        output: dict[str, Any] | None = None
        error: dict[str, Any] | None = None
        token = REPLY_BY.set(reply_by(item))
        try:
            output = await self.handle(item)
        except ToolError as exc:
            error = {"code": "tool_error", "message": str(exc)[:1000]}
        except Exception as exc:  # noqa: BLE001
            log.exception("relay item %s failed", message_id)
            error = {"code": "internal_error", "message": f"{type(exc).__name__}: {exc}"[:1000]}
        finally:
            REPLY_BY.reset(token)
        if output is not None and len(json.dumps(output, default=str).encode()) > MAX_OUTPUT_BYTES:
            output = {**output, "summary": str(output.get("summary", ""))[:2000]}
        reply = {"message_id": message_id, **({"output": output} if error is None else {"error": error})}
        status: Any = None
        if message_id:
            until = (reply_by(item) or time.time() + 40) + REPLY_MARGIN_S + 5
            try:
                result = await self._send_reply(client, json.loads(json.dumps(reply, default=str)), until)
                status = _payload(result)
                if getattr(result, "is_error", False) and error is not None:
                    # The error object may only allow "code".
                    result = await self._send_reply(
                        client, {"message_id": message_id, "error": {"code": error["code"]}}, until)
                    status = _payload(result)
            except Exception as exc:  # noqa: BLE001
                status = f"reply failed: {type(exc).__name__}: {exc}"
                log.warning("relay reply for %s failed: %s", message_id, exc)
        self.handled += 1
        self._write(
            "reply",
            {"message_id": message_id, "ms": round((time.time() - started) * 1000), "reply": reply, "status": status},
        )

    async def _send_reply(self, client: Client, reply: dict[str, Any], until: float) -> Any:
        """endpoint_reply that survives a dropped connection. Run 2 lost 90 finished answers: the relay
        reconnected while they were being worked on and their reply session was closed. Try the session the item
        came with, then the live connection's, then a fresh one-off session, until just after the deadline."""
        attempt = 0
        while True:
            attempt += 1
            try:
                if attempt == 1:
                    return await client.call_tool("endpoint_reply", reply)
                live = self._replies
                if attempt == 2 and live is not None and live is not client:
                    return await live.call_tool("endpoint_reply", reply)
                return await self._one_off_reply(reply)
            except Exception as exc:  # noqa: BLE001
                if time.time() >= until or attempt >= 5:
                    raise
                self._write("reply_retry", {"message_id": reply.get("message_id"), "attempt": attempt,
                                            "error": f"{type(exc).__name__}: {exc}"[:200]})
                await asyncio.sleep(min(1.0 * attempt, max(0.0, until - time.time())))

    async def _one_off_reply(self, reply: dict[str, Any]) -> Any:
        headers = {"Authorization": f"Bearer {self.settings.relay_key}"}
        async with httpx2.AsyncClient(headers=headers, timeout=httpx2.Timeout(20.0, connect=10.0)) as http:
            async with Client(streamable_http_client(self.settings.relay_url, http_client=http),
                              read_timeout_seconds=20) as client:
                return await client.call_tool("endpoint_reply", reply)

    async def handle(self, item: dict[str, Any]) -> dict[str, Any]:
        kind = str(_first(item, "kind", "type") or "call").lower()
        if kind in ("health", "probe", "ping"):
            return await self.door.call_tool("describe", {})
        if kind == "webhook":
            body = _as_dict(_first(item, "body", "payload", "data", "event")) or {}
            envelope = body if "type" in body else {
                "type": _first(item, "event_type", "webhook_type") or body.get("type"),
                "timestamp": _first(item, "timestamp"),
                "data": _as_dict(body.get("data")) or body,
            }
            webhook_id = str(
                _first(item, "webhook_id", "event_id")
                or _first(_as_dict(item.get("headers")), "webhook-id")
                or _first(item, "message_id", "id")
            )
            run_id = _first(item, "run_id") or _first(body, "run_id")
            product_id = _first(item, "product_id") or _first(body, "product_id")
            return await self.door.world_webhook(
                webhook_id=webhook_id, envelope=envelope, product_id=product_id, run_id=run_id
            )
        name, arguments = read_call(item)
        if name is None:
            raise ToolError(f"relay item of kind {kind!r} names no tool")
        if name == "initialize":
            return {"name": "trp2-delivery-harness", "contract_version": "1"}
        if name == "tools/list":
            tools = await self.door.mcp.list_tools()
            return {"tools": [t.model_dump(by_alias=True, exclude_none=True) for t in tools]}
        return await self.door.call_tool(name, arguments)

    def _write(self, event: str, data: Any) -> None:
        from harness.frontdoor.app import redact

        entry = {"at": time.time(), "event": event, "data": redact(data)}
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, default=str) + "\n")


def _payload(result: Any) -> Any:
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        return structured
    content = getattr(result, "content", None) or []
    for part in content:
        text = getattr(part, "text", None)
        if text:
            try:
                return json.loads(text)
            except ValueError:
                return text
    return {}
