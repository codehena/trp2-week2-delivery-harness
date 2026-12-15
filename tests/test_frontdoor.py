import asyncio
import time

from harness.traffic.router import LiveTarget

from .conftest import mcp_client, payload

WORLD = {"mcp_url": "http://world.invalid/mcp", "factory_token": "f-tok", "app_token": "a-tok", "expires_at": "x"}


def order(order_id="o-1", **extra):
    return {
        "order_id": order_id,
        "run_id": "run-1",
        "kind": "new_product",
        "client_name": "Halden Trail",
        "request_text": "build a refund desk",
        "world": WORLD,
        "virtual_now": "2026-12-14T09:00:00Z",
        **extra,
    }


async def test_tools_listed(running):
    async with mcp_client(running.url) as client:
        names = {tool.name for tool in (await client.list_tools()).tools}
    assert {"describe", "submit_order", "order_status", "deliver"} <= names


async def test_describe_is_fast(running):
    async with mcp_client(running.url) as client:
        started = time.time()
        await client.call_tool("describe", {})
    assert time.time() - started < 5


async def test_submit_order_is_idempotent(running):
    async with mcp_client(running.url) as client:
        first = payload(await client.call_tool("submit_order", order()))
        second = payload(await client.call_tool("submit_order", order(request_text="different")))
    assert first["accepted"] is True
    assert first == second
    assert running.door.store.get_order("o-1")["request_text"] == "build a refund desk"


async def test_order_status_after_submit(running):
    async with mcp_client(running.url) as client:
        await client.call_tool("submit_order", order())
        status = payload(await client.call_tool("order_status", {"order_id": "o-1"}))
        unknown = await client.call_tool("order_status", {"order_id": "nope"})
    assert status["state"] == "queued"
    assert unknown.is_error


async def test_change_needs_product_id(running):
    async with mcp_client(running.url) as client:
        result = await client.call_tool("submit_order", order("o-2", kind="change"))
    assert result.is_error


async def test_world_tokens_are_not_logged(running):
    async with mcp_client(running.url) as client:
        await client.call_tool("submit_order", order())
    log_text = (running.door.settings.log_dir / "frontdoor.jsonl").read_text()
    assert "f-tok" not in log_text and "a-tok" not in log_text


def delivery(request_id="r-1", product_id="p-1"):
    return {
        "product_id": product_id,
        "request_id": request_id,
        "kind": "ticket.created",
        "virtual_now": "2026-12-14T10:00:00Z",
        "payload": {"ticket_id": "T1"},
    }


async def test_deliver_without_live_version_is_rejected(running):
    async with mcp_client(running.url) as client:
        result = payload(await client.call_tool("deliver", delivery()))
    assert result["status"] == "rejected" and result.get("served_by_version") is None


async def test_repeated_request_id_returns_first_answer_and_runs_once(running):
    calls = []

    async def handler(d):
        calls.append(d["request_id"])
        return {"status": "handled", "summary": f"call {len(calls)}"}

    running.door.registry.set_live("p-1", LiveTarget("v1", handler))
    async with mcp_client(running.url) as client:
        first = payload(await client.call_tool("deliver", delivery()))
        running.door.registry.set_live("p-1", LiveTarget("v2", handler))
        second = payload(await client.call_tool("deliver", delivery()))
    assert first == second
    assert first["served_by_version"] == "v1" and first["summary"] == "call 1"
    assert calls == ["r-1"]
    assert running.door.store.get_delivery("r-1")["repeat_count"] == 1


async def test_concurrent_duplicate_waits_for_in_flight_result(running):
    calls = []

    async def slow(d):
        calls.append(d["request_id"])
        await asyncio.sleep(0.5)
        return {"status": "handled", "summary": "done"}

    running.door.registry.set_live("p-1", LiveTarget("v1", slow))
    async with mcp_client(running.url) as a, mcp_client(running.url) as b:
        first, second = await asyncio.gather(
            a.call_tool("deliver", delivery()), b.call_tool("deliver", delivery())
        )
    assert payload(first) == payload(second)
    assert calls == ["r-1"]


async def test_slow_version_answers_deferred_before_deadline(running):
    running.door.router.deadline_s = 2.0
    running.door.router.safety_margin_s = 1.0
    finished = asyncio.Event()

    async def very_slow(d):
        await asyncio.sleep(1.5)
        finished.set()
        return {"status": "handled", "summary": "late"}

    running.door.registry.set_live("p-1", LiveTarget("v1", very_slow))
    async with mcp_client(running.url) as client:
        started = time.time()
        result = payload(await client.call_tool("deliver", delivery()))
        elapsed = time.time() - started
        again = payload(await client.call_tool("deliver", delivery()))
    assert result["status"] == "deferred" and result["served_by_version"] == "v1"
    assert elapsed < 1.5
    assert again == result


async def test_app_error_is_answered_not_hung(running):
    async def broken(d):
        raise RuntimeError("boom")

    running.door.registry.set_live("p-1", LiveTarget("v1", broken))
    async with mcp_client(running.url) as client:
        result = payload(await client.call_tool("deliver", delivery()))
    assert result["status"] == "rejected" and result["summary"] == "app error: RuntimeError"
