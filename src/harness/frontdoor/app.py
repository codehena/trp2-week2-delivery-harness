"""The front door: an MCP server implementing Factory contract v1.

Tools: describe, submit_order, order_status, deliver. Every HTTP call is checked by
SimHoursAuthMiddleware (Bearer + HMAC signature) before the MCP layer sees it. The MCP endpoint is
/mcp (Streamable HTTP, stateless, JSON responses); /healthz is open for liveness checks.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import time
from collections.abc import AsyncIterator
from typing import Any, Literal

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, ConfigDict, Field
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.types import ASGIApp

from harness.config import CONTRACT_VERSION, HARNESS_NAME, HARNESS_VERSION, Settings, load_settings
from harness.frontdoor.auth import SimHoursAuthMiddleware
from harness.deploy.supervisor import Supervisor
from harness.orders.pipeline import OrderPipeline
from harness.orders.worker import OrderWorker, Pipeline
from harness.store.db import Store
from harness.traffic.router import DeliveryRouter, VersionRegistry

log = logging.getLogger("harness.frontdoor")

SECRET_KEYS = re.compile(r"token|secret|key|password|authorization", re.IGNORECASE)


# ---- tool input / output shapes ---------------------------------------------------------------


class World(BaseModel):
    model_config = ConfigDict(extra="allow")
    mcp_url: str
    factory_token: str
    app_token: str | None = None
    expires_at: str | None = None


class DescribeResult(BaseModel):
    contract_version: str
    name: str
    version: str
    repo_url: str
    harnesses: list[str]
    models: list[str]


class SubmitOrderResult(BaseModel):
    accepted: bool
    product_id: str
    message: str


class OrderStatusResult(BaseModel):
    state: Literal["queued", "discovering", "building", "testing", "deploying", "live", "failed"]
    stage: str | None = None
    note: str | None = None
    release: dict[str, Any] | None = None


class DeliverResult(BaseModel):
    request_id: str
    status: Literal["handled", "deferred", "rejected"]
    served_by_version: str | None = None
    summary: str = ""


# ---- helpers ----------------------------------------------------------------------------------


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: ("<redacted>" if SECRET_KEYS.search(k) else redact(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def new_product_id(client_name: str, order_id: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", client_name.lower()).strip("-")[:40] or "product"
    return f"{slug}-{hashlib.sha256(order_id.encode()).hexdigest()[:6]}"


class CallLog:
    """Append-only JSONL of every front-door tool call (secrets redacted)."""

    def __init__(self, settings: Settings):
        settings.log_dir.mkdir(parents=True, exist_ok=True)
        self.path = settings.log_dir / "frontdoor.jsonl"

    def write(self, tool: str, arguments: dict[str, Any], result: Any, started: float, error: str | None = None):
        entry = {
            "at": time.time(),
            "tool": tool,
            "ms": round((time.time() - started) * 1000, 1),
            "arguments": redact(arguments),
            "result": redact(result),
            "error": error,
        }
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, default=str) + "\n")


# ---- the app ----------------------------------------------------------------------------------


class FrontDoor:
    def __init__(self, settings: Settings, pipeline: Pipeline | None = None):
        self.settings = settings
        self.store = Store(settings.db_path)
        self.registry = VersionRegistry()
        self.router = DeliveryRouter(
            self.store,
            self.registry,
            deadline_s=settings.default_deliver_deadline_s,
            safety_margin_s=settings.deliver_safety_margin_s,
        )
        self.supervisor = Supervisor(request_timeout_s=settings.default_deliver_deadline_s)
        self.pipeline = OrderPipeline(settings, self.store, self.registry, self.supervisor)
        self.worker = OrderWorker(self.store, pipeline or self.pipeline)
        self.calls = CallLog(settings)
        self.mcp = self._build_mcp()

    def _build_mcp(self) -> MCPServer:
        mcp = MCPServer(name=HARNESS_NAME, version=HARNESS_VERSION)
        settings, store, calls = self.settings, self.store, self.calls

        @mcp.tool(description="Describe this harness (Factory contract v1).")
        async def describe() -> DescribeResult:
            started = time.time()
            result = DescribeResult(
                contract_version=CONTRACT_VERSION,
                name=HARNESS_NAME,
                version=HARNESS_VERSION,
                repo_url=settings.repo_url,
                harnesses=settings.harnesses,
                models=settings.models,
            )
            calls.write("describe", {}, result.model_dump(), started)
            return result

        @mcp.tool(description="Accept an order (new_product or change). Repeating an order_id is one order.")
        async def submit_order(
            order_id: str,
            kind: Literal["new_product", "change"],
            world: World,
            run_id: str | None = None,
            product_id: str | None = None,
            client_name: str | None = None,
            request_text: str | None = None,
            virtual_now: str | None = None,
            model_gateway: dict[str, Any] | None = None,
        ) -> SubmitOrderResult:
            started = time.time()
            arguments = {
                "order_id": order_id,
                "run_id": run_id,
                "kind": kind,
                "product_id": product_id,
                "client_name": client_name,
                "request_text": request_text,
                "world": world.model_dump(),
                "virtual_now": virtual_now,
                "model_gateway": model_gateway,
            }
            existing = store.get_order(order_id)
            if existing is not None:
                result = SubmitOrderResult(**existing["accepted"])
                calls.write("submit_order", arguments, {"repeat": True, **result.model_dump()}, started)
                return result
            if kind == "change":
                if not product_id:
                    calls.write("submit_order", arguments, None, started, "change without product_id")
                    raise ToolError("a change order needs product_id")
                target_product = product_id
            else:
                target_product = product_id or new_product_id(client_name or "client", order_id)
            accepted = SubmitOrderResult(
                accepted=True,
                product_id=target_product,
                message=f"{kind} order accepted; work continues in the background",
            )
            order = {**arguments, "product_id": target_product}
            created, stored = store.insert_order_once(order, accepted.model_dump())
            if created:
                store.ensure_product(target_product, client_name, run_id)
                self.worker.enqueue(order_id)
            result = SubmitOrderResult(**stored)
            calls.write("submit_order", arguments, result.model_dump(), started)
            return result

        @mcp.tool(description="State of an order: queued, discovering, building, testing, deploying, live or failed.")
        async def order_status(order_id: str) -> OrderStatusResult:
            started = time.time()
            order = store.get_order(order_id)
            if order is None:
                calls.write("order_status", {"order_id": order_id}, None, started, "unknown order")
                raise ToolError(f"unknown order_id {order_id!r}")
            result = OrderStatusResult(
                state=order["state"], stage=order["stage"], note=order["note"], release=order["release"]
            )
            calls.write("order_status", {"order_id": order_id}, result.model_dump(), started)
            return result

        @mcp.tool(description="Serve one live request through the product's live version. Same request_id, same answer.")
        async def deliver(
            product_id: str,
            request_id: str,
            kind: str,
            virtual_now: str | None = None,
            payload: dict[str, Any] | None = None,
        ) -> DeliverResult:
            started = time.time()
            delivery = {
                "product_id": product_id,
                "request_id": request_id,
                "kind": kind,
                "virtual_now": virtual_now,
                "payload": payload or {},
            }
            response = await self.router.deliver(delivery)
            result = DeliverResult(**response)
            calls.write("deliver", delivery, result.model_dump(), started)
            return result

        return mcp

    def asgi_app(self) -> ASGIApp:
        mcp_app = self.mcp.streamable_http_app(
            stateless_http=True,
            json_response=True,
            # Callers are authenticated by HMAC signature; the Host header is the public tunnel name.
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )

        async def healthz(_: Request) -> JSONResponse:
            return JSONResponse({"ok": True, "name": HARNESS_NAME, "version": HARNESS_VERSION})

        @contextlib.asynccontextmanager
        async def lifespan(_: Starlette) -> AsyncIterator[None]:
            async with mcp_app.router.lifespan_context(mcp_app):
                await self.pipeline.restore()
                self.worker.start()
                try:
                    yield
                finally:
                    await self.worker.stop()
                    await self.supervisor.stop_all()

        outer = Starlette(routes=[Route("/healthz", healthz), Mount("/", app=mcp_app)], lifespan=lifespan)
        return SimHoursAuthMiddleware(
            outer,
            secret_getter=lambda: self.settings.registration_secret,
            tolerance_s=self.settings.signature_tolerance_s,
        )


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = load_settings()
    if not settings.registration_secret:
        log.warning("SIMHOURS_REGISTRATION_SECRET is not set: every call will be refused")
    app = FrontDoor(settings).asgi_app()
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    main()
