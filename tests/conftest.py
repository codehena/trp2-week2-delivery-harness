"""Shared fixtures: a real uvicorn server on a free port, and a signing MCP client."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx2
import pytest
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from harness.config import Settings
from harness.frontdoor.app import FrontDoor
from harness.frontdoor.auth import signature_header, webhook_headers

SECRET = "test-registration-secret"


def make_settings(tmp: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = dict(
        registration_secret=SECRET,
        port=0,
        host="127.0.0.1",
        data_dir=tmp,
        repo_url="https://example.invalid/harness",
        signature_tolerance_s=300,
        default_deliver_deadline_s=60,
        deliver_safety_margin_s=8,
        harnesses=["trp2-builder-loop"],
        models=["test-model"],
        records_dir=tmp / "records",
    )
    values.update(overrides)
    return Settings(**values)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@dataclass
class Running:
    door: FrontDoor
    url: str


async def _noop_pipeline(order: dict[str, Any]) -> None:
    return None


@pytest.fixture
def running(tmp_path: Path) -> Iterator[Running]:
    door = FrontDoor(make_settings(tmp_path), pipeline=_noop_pipeline)
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(door.asgi_app(), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("server did not start")
        time.sleep(0.05)
    try:
        yield Running(door=door, url=f"http://127.0.0.1:{port}")
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        door.store.close()


def signing_http_client(
    secret: str = SECRET, *, bearer: str | None = None, skew_s: int = 0, scheme: str = "simhours"
) -> httpx2.AsyncClient:
    async def sign(request: httpx2.Request) -> None:
        body = request.content if request.method != "GET" else b""
        if scheme == "webhooks":
            request.headers.update(webhook_headers(secret, body, f"msg_{uuid.uuid4().hex}", int(time.time()) + skew_s))
            return
        request.headers["Authorization"] = f"Bearer {bearer if bearer is not None else secret}"
        request.headers["X-SimHours-Signature"] = signature_header(secret, body, int(time.time()) + skew_s)

    return httpx2.AsyncClient(event_hooks={"request": [sign]}, timeout=30)


@asynccontextmanager
async def mcp_client(url: str, **kwargs: Any) -> AsyncIterator[Client]:
    async with signing_http_client(**kwargs) as http:
        async with Client(streamable_http_client(f"{url}/mcp", http_client=http)) as client:
            yield client


def payload(result: Any) -> Any:
    if result.structured_content is not None:
        return result.structured_content
    return json.loads(result.content[0].text)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


__all__ = ["SECRET", "Running", "mcp_client", "payload", "signing_http_client", "asyncio"]
