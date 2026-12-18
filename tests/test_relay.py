"""Relay transport, webhook routing and the contract details from the Sim Hours guide."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from typing import Any

import httpx2
import pytest
import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from harness.frontdoor.app import FrontDoor
from harness.frontdoor.auth import webhook_headers
from harness.frontdoor.relay import RelayLoop, read_call
from harness.orders.pipeline import next_version, world_reachable
from harness.traffic.router import LiveTarget

from .conftest import _noop_pipeline, free_port, make_settings, mcp_client, payload

RELAY_KEY = "swrelay.v1.test-key"


class FakeRelay:
    """Sim Hours' relay side: an inbox of items, acks and replies, behind a bearer key."""

    def __init__(self) -> None:
        self.inbox: list[dict[str, Any]] = []
        self.acked: list[str] = []
        self.replies: dict[str, dict[str, Any]] = {}
        self.auth_seen: set[str] = set()
        mcp = MCPServer(name="fake-relay")

        @mcp.tool()
        async def endpoint_inbox_next(wait_s: int = 20) -> dict:
            deadline = time.time() + min(wait_s, 1)
            while time.time() < deadline:
                if self.inbox:
                    return {"item": self.inbox.pop(0)}
                await asyncio.sleep(0.02)
            return {"item": None}

        @mcp.tool()
        async def endpoint_inbox_ack(message_id: str) -> dict:
            self.acked.append(message_id)
            return {"acked": True}

        @mcp.tool()
        async def endpoint_reply(message_id: str, output: dict | None = None, error: dict | None = None) -> dict:
            if message_id in self.replies:
                return {"status": "duplicate"}
            self.replies[message_id] = {"output": output, "error": error}
            return {"status": "accepted"}

        app = mcp.streamable_http_app(
            stateless_http=True,
            json_response=True,
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )
        relay = self

        async def asgi(scope, receive, send):
            if scope["type"] == "http":
                headers = dict(scope["headers"])
                relay.auth_seen.add(headers.get(b"authorization", b"").decode())
                if headers.get(b"authorization") != f"Bearer {RELAY_KEY}".encode():
                    await send({"type": "http.response.start", "status": 401, "headers": []})
                    await send({"type": "http.response.body", "body": b"no"})
                    return
            await app(scope, receive, send)

        self.app = asgi

    async def wait_reply(self, message_id: str, timeout: float = 10) -> dict[str, Any]:
        deadline = time.time() + timeout
        while message_id not in self.replies:
            if time.time() > deadline:
                raise AssertionError(f"no reply for {message_id}")
            await asyncio.sleep(0.02)
        return self.replies[message_id]


@pytest.fixture
def relay_server():
    relay = FakeRelay()
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(relay.app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        assert time.time() < deadline
        time.sleep(0.05)
    yield relay, f"http://127.0.0.1:{port}/mcp"
    server.should_exit = True
    thread.join(timeout=10)


WORLD = {"mcp_url": "https://world.invalid/api/mcp/runs/r1", "factory_token": "f", "app_token": "a",
         "webhook_secret": "whsec_" + "c2VjcmV0LWtleS1mb3Itd2ViaG9va3MtMTIzNA=="}


async def test_relay_answers_health_calls_and_webhooks(tmp_path: Path, relay_server):
    relay, url = relay_server
    door = FrontDoor(make_settings(tmp_path, relay_url=url, relay_key=RELAY_KEY, relay_pollers=2),
                     pipeline=_noop_pipeline)

    seen: list[dict] = []

    async def app(delivery: dict) -> dict:
        seen.append(delivery)
        return {"status": "handled", "summary": f"{delivery['kind']} ok"}

    loop = RelayLoop(door, door.settings)
    loop.start()
    try:
        relay.inbox += [
            {"message_id": "m1", "kind": "health", "sent_wall_ms": 1},
            {"message_id": "m2", "kind": "call", "tool": "describe", "arguments": {}},
            {"message_id": "m3", "kind": "call", "call": {"name": "submit_order", "arguments": {
                "order_id": "o1", "run_id": "r1", "kind": "new_product", "client_name": "Halden Trail",
                "request_text": "refund desk", "world": WORLD, "virtual_now": "2026-12-14T09:00:00Z"}}},
            {"message_id": "m4", "kind": "call", "payload": {"method": "tools/call", "params": {
                "name": "order_status", "arguments": {"order_id": "nope"}}}},
        ]
        health = await relay.wait_reply("m1")
        assert health["output"]["contract_version"] == "1"
        assert (await relay.wait_reply("m2"))["output"]["name"] == "trp2-delivery-harness"
        accepted = (await relay.wait_reply("m3"))["output"]
        assert accepted["accepted"] is True
        missing = await relay.wait_reply("m4")
        assert missing["error"]["code"] == "tool_error" and missing["output"] is None

        pid = accepted["product_id"]
        door.registry.set_live(pid, LiveTarget("1.0.0", app))
        envelope = {"type": "approval.decided", "timestamp": "2026-12-14T10:00:00Z",
                    "data": {"approval_id": "ap1", "decision": "approved", "by": "rosa"}}
        relay.inbox += [
            {"message_id": "m5", "kind": "webhook", "run_id": "r1", "webhook_id": "wh1", "body": envelope},
            {"message_id": "m6", "kind": "webhook", "run_id": "r1", "webhook_id": "wh1", "body": envelope},
        ]
        first = (await relay.wait_reply("m5"))["output"]
        second = (await relay.wait_reply("m6"))["output"]
        assert first["status"] == "handled" and second == first
        assert len(seen) == 1 and seen[0]["kind"] == "approval.decided"
        assert seen[0]["payload"]["data"]["approval_id"] == "ap1"
        assert relay.acked[:4] == ["m1", "m2", "m3", "m4"]
        assert relay.auth_seen == {f"Bearer {RELAY_KEY}"}
        log_text = (tmp_path / "logs" / "relay.jsonl").read_text()
        assert '"factory_token": "<redacted>"' in log_text
    finally:
        await loop.stop()
        door.store.close()


def test_read_call_shapes():
    assert read_call({"tool": "describe"}) == ("describe", {})
    assert read_call({"name": "deliver", "arguments": {"a": 1}}) == ("deliver", {"a": 1})
    assert read_call({"request": json.dumps({"method": "tools/call", "params": {"name": "describe"}})}) == (
        "describe", {})
    assert read_call({"kind": "call"}) == (None, {})


def test_versions_and_world_guard():
    assert next_version("1.0.0") == "1.1.0" and next_version("1.1.0") == "1.2.0" and next_version("v1") == "1.1.0"
    assert world_reachable("https://simhours.example/api/mcp/runs/r1")
    assert world_reachable("http://127.0.0.1:5000/mcp")
    assert not world_reachable("synthetic://contract-check") and not world_reachable("")


async def test_order_status_release_is_a_version_string(running):
    async with mcp_client(running.url) as client:
        await client.call_tool("submit_order", {"order_id": "o9", "run_id": "r9", "kind": "new_product",
                                                "client_name": "X", "request_text": "y", "world": WORLD})
        running.door.store.update_order("o9", state="live", stage="live", note="1.0.0 live",
                                        release={"product_id": "p", "version": "1.0.0", "commit_sha": "abc1234"})
        status = payload(await client.call_tool("order_status", {"order_id": "o9"}))
    assert status["release"] == "1.0.0" and status["state"] == "live"


async def test_repeated_webhook_id_gets_the_first_answer(running):
    async with mcp_client(running.url, scheme="webhooks") as client:
        await client.call_tool("describe", {})
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "submit_order", "arguments": {"order_id": "dup-1", "run_id": "r", "kind": "new_product",
                                              "client_name": "C", "request_text": "t", "world": WORLD}}}).encode()
    headers = {"content-type": "application/json", "accept": "application/json, text/event-stream",
               **webhook_headers("test-registration-secret", body, "msg_dup")}
    async with httpx2.AsyncClient() as http:
        first = await http.post(f"{running.url}/mcp", content=body, headers=headers)
        again = await http.post(f"{running.url}/mcp", content=body, headers=headers)
    assert first.status_code == 200 and again.status_code == 200
    assert again.content == first.content
    log_lines = (Path(running.door.settings.log_dir) / "frontdoor.jsonl").read_text().splitlines()
    assert sum('"dup-1"' in line and '"submit_order"' in line for line in log_lines) == 1


async def test_hooks_route_checks_the_runs_webhook_secret(running):
    async with mcp_client(running.url) as client:
        accepted = payload(await client.call_tool("submit_order", {
            "order_id": "o-h", "run_id": "r-h", "kind": "new_product", "client_name": "H", "request_text": "t",
            "world": WORLD}))
    pid = accepted["product_id"]
    seen: list[dict] = []

    async def app(delivery: dict) -> dict:
        seen.append(delivery)
        return {"status": "handled", "summary": "ok"}

    running.door.registry.set_live(pid, LiveTarget("1.0.0", app))
    body = json.dumps({"type": "approval.decided", "timestamp": "2026-12-14T10:00:00Z",
                       "data": {"approval_id": "ap1", "decision": "approved"}}).encode()
    async with httpx2.AsyncClient() as http:
        wrong = await http.post(f"{running.url}/hooks/{pid}", content=body,
                                headers=webhook_headers("whsec_d3Jvbmc=", body, "wh-x"))
        good = await http.post(f"{running.url}/hooks/{pid}", content=body,
                               headers=webhook_headers(WORLD["webhook_secret"], body, "wh-1"))
        again = await http.post(f"{running.url}/hooks/{pid}", content=body,
                                headers=webhook_headers(WORLD["webhook_secret"], body, "wh-1"))
    assert wrong.status_code == 401
    assert good.status_code == 200 and good.json()["status"] == "handled"
    assert again.json() == good.json() and len(seen) == 1


async def test_answers_carry_no_nulls(running):
    """Sim Hours' output schemas type optional fields as strings: an empty one must be left out."""
    async with mcp_client(running.url) as client:
        await client.call_tool("submit_order", {"order_id": "o-n", "run_id": "r-n", "kind": "new_product",
                                                "client_name": "N", "request_text": "t", "world": WORLD})
        status = payload(await client.call_tool("order_status", {"order_id": "o-n"}))
        delivered = payload(await client.call_tool("deliver", {"product_id": "none", "request_id": "q-n",
                                                               "kind": "ticket.created", "payload": {}}))
    assert None not in status.values() and "release" not in status
    assert None not in delivered.values() and "served_by_version" not in delivered
    relayed = await running.door.call_tool("deliver", {"product_id": "none", "request_id": "q-n2",
                                                       "kind": "ticket.created", "payload": {}})
    assert None not in relayed.values() and relayed["status"] == "rejected"


def test_world_envelope_is_unwrapped():
    from harness.world.client import WorldError, unwrap_envelope

    assert unwrap_envelope("view", {"ok": True, "data": {"personas": []}, "error": None, "grade": None}) == {
        "personas": []}
    with pytest.raises(WorldError, match="persona_unknown"):
        unwrap_envelope("ask_person", {"ok": False, "data": None, "error": {"code": "persona_unknown",
                                                                             "message": "rosa"}})
    assert unwrap_envelope("x", {"answer": "plain"}) == {"answer": "plain"}


def test_people_read_from_view_personas():
    from harness.discovery.refund_desk import _people_from_view

    view = {"personas": [{"id": "sam", "display_name": "Sam · Shop owner", "role": "shop-owner"}]}
    assert list(_people_from_view(view)) == ["sam"]


async def test_a_new_run_reusing_an_order_id_is_a_new_order(running):
    """factory-contract-check sends order_id check-order-1 in every run."""
    base = {"order_id": "check-order-1", "kind": "new_product", "client_name": "Contract check shop",
            "request_text": "t", "world": WORLD}
    async with mcp_client(running.url) as client:
        first = payload(await client.call_tool("submit_order", {**base, "run_id": "run-A"}))
        repeat = payload(await client.call_tool("submit_order", {**base, "run_id": "run-A"}))
        second = payload(await client.call_tool("submit_order", {**base, "run_id": "run-B"}))
        status = payload(await client.call_tool("order_status", {"order_id": "check-order-1"}))
    assert repeat == first
    assert second["accepted"] is True and second["product_id"] != first["product_id"]
    order = running.door.store.get_order("check-order-1")
    assert order["run_id"] == "run-B" and order["product_id"] == second["product_id"]
    assert status["state"] == "queued"
    assert running.door.store.get_order("check-order-1@run-A")["run_id"] == "run-A"


async def test_a_request_id_reused_by_another_run_is_served_again(running):
    calls: list[str] = []

    async def app(delivery: dict) -> dict:
        calls.append(delivery["product_id"])
        return {"status": "handled", "summary": f"served {delivery['product_id']}"}

    running.door.registry.set_live("prod-A", LiveTarget("1.0.0", app))
    running.door.registry.set_live("prod-B", LiveTarget("1.0.0", app))
    async with mcp_client(running.url) as client:
        a = payload(await client.call_tool("deliver", {"product_id": "prod-A", "request_id": "CK-1",
                                                       "kind": "ticket.created", "payload": {}}))
        a_again = payload(await client.call_tool("deliver", {"product_id": "prod-A", "request_id": "CK-1",
                                                             "kind": "ticket.created", "payload": {}}))
        b = payload(await client.call_tool("deliver", {"product_id": "prod-B", "request_id": "CK-1",
                                                       "kind": "ticket.created", "payload": {}}))
    assert a_again == a and a["summary"] == "served prod-A"
    assert b["summary"] == "served prod-B"
    assert calls == ["prod-A", "prod-B"]


def test_restore_skips_runs_whose_world_expired():
    from harness.orders.pipeline import run_expired

    assert run_expired({"world": {"expires_at": "2026-01-05T08:00:00+00:00"}})
    assert not run_expired({"world": {"expires_at": "2999-01-01T00:00:00Z"}})
    assert not run_expired({"world": {}})


def test_gate_is_reused_only_for_identical_code(tmp_path):
    from harness.orders.pipeline import code_digest

    for name in ("a", "b"):
        (tmp_path / name / "refund_desk").mkdir(parents=True)
        (tmp_path / name / "tests").mkdir()
        (tmp_path / name / "refund_desk" / "x.py").write_text("x = 1\n")
        (tmp_path / name / "tests" / "test_x.py").write_text("def test(): pass\n")
        (tmp_path / name / "mold").mkdir()
        (tmp_path / name / "mold" / "policy.json").write_text(name)
    assert code_digest(tmp_path / "a") == code_digest(tmp_path / "b")  # policy data differs, code does not
    (tmp_path / "b" / "refund_desk" / "x.py").write_text("x = 2\n")
    assert code_digest(tmp_path / "a") != code_digest(tmp_path / "b")


def test_inner_service_envelope_is_unwrapped():
    from harness.world.client import unwrap_envelope

    wrapped = {"ok": True, "error": None, "grade": None, "data": {
        "status": "ok", "replayed": False, "tool": "payments_get",
        "response": {"order_id": "CKO-1", "paid": 1000}}}
    assert unwrap_envelope("payments_get", wrapped) == {"order_id": "CKO-1", "paid": 1000}


def test_unstated_deductions_default_to_zero():
    from harness.discovery.refund_desk import Exchange, build_mold

    order = {"order_id": "o", "product_id": "p", "client_name": "Shop", "request_text": "refund what they ask"}
    quiet = build_mold(order, [Exchange("sam", "q", "Ask me anything.", 0.0, "q01")], {}, "policy-v1")
    params = quiet["policy"]["versions"][0]["params"]
    assert params["label_fee_cents"]["value"] == 0 and params["incomplete_deduction_pct"]["value"] == 0
    page = Exchange("policy:returns", "policy_read returns",
                    "R5: an $8 label fee is deducted once per return. R7: 15% off incomplete kits.", 0.0, "p01")
    halden = build_mold(order, [page], {}, "policy-v1")["policy"]["versions"][0]["params"]
    assert halden["label_fee_cents"]["value"] == 800 and halden["label_fee_cents"]["source"] == "conversation"
    assert halden["incomplete_deduction_pct"]["value"] == 15


def test_unstated_signature_uses_the_client_name():
    from harness.discovery.refund_desk import Exchange, build_mold

    order = {"order_id": "o", "product_id": "p", "client_name": "Contract check shop", "request_text": "r"}
    params = build_mold(order, [Exchange("sam", "q", "Ask me anything.", 0.0, "q01")], {}, "v1")["policy"]["versions"][0]["params"]
    assert params["signature"]["value"] == "Contract check shop Support"


class StrictRelay:
    """Closer to the real relay: requests on one MCP session are served one at a time, long polls
    really wait, and more than 4 polls at once are refused (leftovers from a restart count too)."""

    def __init__(self, zombie_polls: int = 0, zombie_for_s: float = 0.0) -> None:
        from mcp.server.mcpserver.exceptions import ToolError

        self.inbox: list[dict[str, Any]] = []
        self.replies: dict[str, float] = {}
        self.active_polls = 0
        self.refused = 0
        self.zombie_polls, self.zombie_until = zombie_polls, time.time() + zombie_for_s
        mcp = MCPServer(name="strict-relay")

        @mcp.tool()
        async def endpoint_inbox_next(wait_s: int = 20) -> dict:
            zombies = self.zombie_polls if time.time() < self.zombie_until else 0
            if self.active_polls + zombies >= 4:
                self.refused += 1
                raise ToolError("relay_too_many_polls: at most 4 long-polls at once per endpoint")
            self.active_polls += 1
            try:
                deadline = time.time() + wait_s
                while time.time() < deadline:
                    if self.inbox:
                        return {"item": self.inbox.pop(0)}
                    await asyncio.sleep(0.02)
                return {"item": None}
            finally:
                self.active_polls -= 1

        @mcp.tool()
        async def endpoint_inbox_ack(message_id: str) -> dict:
            return {"acked": True}

        @mcp.tool()
        async def endpoint_reply(message_id: str, output: dict | None = None, error: dict | None = None) -> dict:
            self.replies.setdefault(message_id, time.time())
            return {"status": "accepted"}

        inner = mcp.streamable_http_app(
            stateless_http=False, json_response=True,
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )
        locks: dict[str, asyncio.Lock] = {}

        async def asgi(scope, receive, send):
            if scope["type"] == "lifespan":
                await inner(scope, receive, send)
                return
            session = dict(scope["headers"]).get(b"mcp-session-id", b"").decode()
            if not session or scope.get("method") != "POST":
                await inner(scope, receive, send)
                return
            async with locks.setdefault(session, asyncio.Lock()):
                await inner(scope, receive, send)

        self.app = asgi


def _serve(app):
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        assert time.time() < deadline
        time.sleep(0.05)
    return server, thread, f"http://127.0.0.1:{port}/mcp"


async def test_health_reply_does_not_wait_behind_long_polls_and_restart_leftovers(tmp_path):
    relay = StrictRelay(zombie_polls=3, zombie_for_s=2.5)  # a restart: 3 old polls still count for 2.5 s
    server, thread, url = _serve(relay.app)
    door = FrontDoor(make_settings(tmp_path, relay_url=url, relay_key=RELAY_KEY, relay_pollers=2, relay_wait_s=3),
                     pipeline=_noop_pipeline)
    loop = RelayLoop(door, door.settings)
    loop.start()
    try:
        await asyncio.sleep(4.0)  # leftovers gone, both pollers now in their long polls
        sent = time.time()
        relay.inbox.append({"message_id": "h1", "kind": "health", "tool": "describe", "args": {}})
        deadline = sent + 10
        while "h1" not in relay.replies:
            assert time.time() < deadline, "no health reply"
            await asyncio.sleep(0.02)
        assert relay.replies["h1"] - sent < 1.5, f"health reply took {relay.replies['h1'] - sent:.1f}s"
        assert relay.refused >= 1  # the leftovers were met, and waited out
        events = [json.loads(line)["event"] for line in (tmp_path / "logs" / "relay.jsonl").read_text().splitlines()]
        assert "connection_error" not in events and "poll_waiting" in events
    finally:
        await loop.stop()
        door.store.close()
        server.should_exit = True
        thread.join(timeout=10)


async def test_reply_does_not_wait_for_a_slow_ack(tmp_path):
    """Sim Hours took 2-3 s per call: ack then reply in series missed the 5 s health budget."""
    relay = StrictRelay()
    slow = relay.app

    async def app(scope, receive, send):
        if scope["type"] == "http" and scope.get("method") == "POST":
            body = b""
            more = True
            while more:
                message = await receive()
                body += message.get("body", b"")
                more = message.get("more_body", False)
            if b"endpoint_inbox_ack" in body:
                await asyncio.sleep(2.0)
            replayed = False

            async def replay():
                nonlocal replayed
                if not replayed:
                    replayed = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return await receive()

            await slow(scope, replay, send)
            return
        await slow(scope, receive, send)

    server, thread, url = _serve(app)
    door = FrontDoor(make_settings(tmp_path, relay_url=url, relay_key=RELAY_KEY, relay_pollers=2, relay_wait_s=2),
                     pipeline=_noop_pipeline)
    loop = RelayLoop(door, door.settings)
    loop.start()
    try:
        await asyncio.sleep(1.5)
        sent = time.time()
        relay.inbox.append({"message_id": "h2", "kind": "health", "tool": "describe", "args": {}})
        while "h2" not in relay.replies:
            assert time.time() < sent + 10
            await asyncio.sleep(0.02)
        assert relay.replies["h2"] - sent < 1.5, f"reply waited for the ack: {relay.replies['h2'] - sent:.1f}s"
    finally:
        await loop.stop()
        door.store.close()
        server.should_exit = True
        thread.join(timeout=10)


async def test_a_reply_survives_a_dropped_session(tmp_path: Path):
    # Larkspur run 2: the relay reconnected while deliveries were being worked on; their reply session was
    # closed and 90 finished answers were lost. The reply now falls back to the live session, then a fresh one.
    from harness.frontdoor.relay import RelayLoop

    class Dead:
        async def call_tool(self, name, args):
            raise RuntimeError("Connection closed")

    class Live:
        def __init__(self):
            self.sent = []

        async def call_tool(self, name, args):
            self.sent.append((name, args))
            return {"status": "accepted"}

    loop = RelayLoop.__new__(RelayLoop)
    loop.log_path = tmp_path / "relay.jsonl"
    live = Live()
    loop._replies = live
    result = await loop._send_reply(Dead(), {"message_id": "m1", "output": {}}, time.time() + 10)
    assert result == {"status": "accepted"} and live.sent == [("endpoint_reply", {"message_id": "m1", "output": {}})]

    loop._replies = None
    fresh = Live()

    async def one_off(reply):
        return await fresh.call_tool("endpoint_reply", reply)

    loop._one_off_reply = one_off
    assert await loop._send_reply(Dead(), {"message_id": "m2"}, time.time() + 10) == {"status": "accepted"}
    async def down(reply):
        raise RuntimeError("Connection closed")

    loop._one_off_reply = down  # every route down: give up after the deadline, do not hang
    started = time.time()
    with pytest.raises(RuntimeError):
        await loop._send_reply(Dead(), {"message_id": "m3"}, time.time() + 0.5)
    assert time.time() - started < 3
