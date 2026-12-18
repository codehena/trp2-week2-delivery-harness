"""The refund desk as a process: POST /deliver, GET /healthz, and a background retry loop.

The harness starts one process per released version (blue-green) and forwards deliveries to it.
Configuration comes from the environment:
  APP_VERSION, APP_PORT, APP_DATA_DIR, APP_POLICY_FILE,
  APP_WORLD_MCP_URL, APP_WORLD_TOKEN          live services (the app token)
  APP_LLM_BASE_URL, APP_LLM_API_KEY, APP_LLM_MODEL   optional, OpenAI-compatible
  APP_BUDGET_S                                 time to spend on one delivery before answering deferred
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx2
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from refund_desk.desk import RefundDesk
from refund_desk.extract import Extractor
from refund_desk.policy import PolicyBook
from refund_desk.services import Services
from refund_desk.store import AppStore

log = logging.getLogger("refund_desk.server")


def unwrap_envelope(tool: str, payload: Any) -> Any:
    """Sim Hours answers {"ok", "data", "error", "grade"}: return data, or raise with the error code."""
    if isinstance(payload, dict) and "ok" in payload and ("data" in payload or "error" in payload):
        if payload.get("ok") is False:
            error = payload.get("error") or {}
            if isinstance(error, dict):
                raise RuntimeError(f"{tool} error: {error.get('code', 'error')}: {error.get('message', '')}")
            raise RuntimeError(f"{tool} error: {error}")
        payload = payload.get("data")
    if isinstance(payload, dict) and "response" in payload and "tool" in payload and "replayed" in payload:
        # Service tools answer {"status", "replayed", "response", "tool"}: the response is the data, unless
        # status says the call was refused ({"status": "error", "response": {"error": "line_unknown"}}).
        if str(payload.get("status", "ok")).lower() not in ("ok", "success", "done"):
            inner = payload.get("response")
            code = inner.get("error") or inner.get("code") if isinstance(inner, dict) else inner
            raise RuntimeError(f"{tool} error: {code or payload.get('status')}")
        return payload["response"]
    return payload


class McpWorld:
    """Calls the world's tools over MCP with the app token. One HTTP client, a session per call."""

    def __init__(self, url: str, token: str, timeout_s: float = 20.0):
        self.url = url
        self.timeout_s = timeout_s
        self.http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=timeout_s)
        self.schemas: dict[str, dict[str, Any]] = {}
        self.call_log: CallLog | None = None

    async def load_schemas(self) -> None:
        async with Client(streamable_http_client(self.url, http_client=self.http)) as client:
            listed = await client.list_tools()
        self.schemas = {tool.name: tool.input_schema or {} for tool in listed.tools}

    async def call(self, tool: str, args: dict[str, Any]) -> Any:
        async with Client(
            streamable_http_client(self.url, http_client=self.http), read_timeout_seconds=self.timeout_s
        ) as client:
            result = await client.call_tool(tool, args)
        if result.structured_content is not None:
            payload: Any = result.structured_content
        else:
            text = "\n".join(getattr(block, "text", "") for block in result.content or [])
            try:
                payload = json.loads(text)
            except ValueError:
                payload = text
        if self.call_log is not None:
            self.call_log.write(tool, args, payload, bool(result.is_error))
        if result.is_error:
            raise RuntimeError(f"{tool} error: {payload}")
        return unwrap_envelope(tool, payload)


class CallLog:
    """Every world call and its answer (secrets redacted, long answers cut), for checking real shapes."""

    SECRET = ("token", "secret", "password", "authorization", "api_key")

    def __init__(self, path: Path, version: str):
        self.path = path
        self.version = version

    def write(self, tool: str, args: dict[str, Any], payload: Any, is_error: bool) -> None:
        clean = {k: ("<redacted>" if any(s in k.lower() for s in self.SECRET) else v) for k, v in args.items()}
        text = json.dumps(payload, default=str)
        entry = {"at": time.time(), "version": self.version, "tool": tool, "args": clean, "is_error": is_error,
                 "result": text if len(text) <= 3000 else text[:3000] + "...(cut)"}
        with contextlib.suppress(OSError):
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry) + "\n")


class UsageLog:
    def __init__(self, path: Path, version: str):
        self.path = path
        self.version = version

    def __call__(self, model: str, usage: dict[str, Any]) -> None:
        entry = {"at": time.time(), "version": self.version, "model": model, **usage}
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")


def build(env: dict[str, str] | None = None) -> Starlette:
    env = dict(os.environ if env is None else env)
    version = env.get("APP_VERSION", "dev")
    data_dir = Path(env.get("APP_DATA_DIR", "var/app")).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    book = PolicyBook.load(Path(env.get("APP_POLICY_FILE") or "mold/policy.json").resolve())
    world = McpWorld(env["APP_WORLD_MCP_URL"], env["APP_WORLD_TOKEN"])
    world.call_log = CallLog(data_dir / "world_calls.jsonl", version)
    schemas_file = env.get("APP_WORLD_SCHEMAS_FILE")
    if schemas_file and Path(schemas_file).exists():
        # The harness saved the world's tool list when it probed: no list_tools round trip at startup.
        with contextlib.suppress(ValueError, OSError):
            tools = json.loads(Path(schemas_file).read_text(encoding="utf-8"))
            world.schemas = {t["name"]: t.get("inputSchema") or {} for t in tools if isinstance(t, dict)}
    services = Services(world.call, world.schemas)
    store = AppStore(data_dir / "desk.sqlite3")
    extractor = Extractor(
        base_url=env.get("APP_LLM_BASE_URL"),
        api_key=env.get("APP_LLM_API_KEY"),
        model=env.get("APP_LLM_MODEL"),
        cache=store,
        on_usage=UsageLog(data_dir / "model_usage.jsonl", version),
    )
    desk = RefundDesk(services, book, store, extractor, version=version,
                      budget_s=float(env.get("APP_BUDGET_S", "100")))
    deliveries_log = data_dir / "deliveries.jsonl"

    async def deliver(request: Request) -> JSONResponse:
        delivery = await request.json()
        started = time.time()
        if not world.schemas:
            with contextlib.suppress(Exception):
                await world.load_schemas()
                services.schemas = world.schemas
        result = await desk.handle(delivery)
        with deliveries_log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": started, "ms": round((time.time() - started) * 1000), "version": version,
                                 "request_id": delivery.get("request_id"), "kind": delivery.get("kind"),
                                 **result}) + "\n")
        return JSONResponse(result)

    async def healthz(_: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "version": version, "policies": [v.version for v in book.versions]})

    approval_wait_s = float(env.get("APP_APPROVAL_CHECK_S", "10"))

    async def retry_loop() -> None:
        while True:
            await asyncio.sleep(3)
            try:
                await desk.retry_pending()
            except Exception:  # noqa: BLE001 - keep the loop alive
                log.exception("retry loop")
            try:
                await desk.check_approvals(approval_wait_s)
            except Exception:  # noqa: BLE001
                log.exception("approval check")

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        if not world.schemas:  # the harness's saved tool list saves this round trip
            with contextlib.suppress(Exception):
                await world.load_schemas()
                services.schemas = world.schemas
        task = asyncio.create_task(retry_loop())
        try:
            yield
        finally:
            task.cancel()
            await world.http.aclose()

    return Starlette(routes=[Route("/deliver", deliver, methods=["POST"]), Route("/healthz", healthz)],
                     lifespan=lifespan)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    port = int(os.environ.get("APP_PORT", "9001"))
    uvicorn.run(build(), host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
