"""Call a running front door the way Sim Hours does and check each tool.

Usage:  uv run python scripts/smoke_frontdoor.py [BASE_URL]
Set SMOKE_AUTH=webhooks to sign with Standard Webhooks headers instead of Bearer + X-SimHours-Signature.
BASE_URL defaults to http://127.0.0.1:$PORT; pass the ngrok https address to test through the tunnel.
The secret comes from SIMHOURS_REGISTRATION_SECRET (or .env). Uses throwaway ids prefixed "smoke-".
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from harness.config import load_settings
from harness.frontdoor.auth import signature_header, webhook_headers


def data(result):
    if result.is_error:
        return {"error": result.content[0].text if result.content else "?"}
    return result.structured_content if result.structured_content is not None else json.loads(result.content[0].text)


async def main() -> int:
    settings = load_settings()
    base = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else f"http://127.0.0.1:{settings.port}"
    secret = settings.registration_secret
    if not secret:
        print("SIMHOURS_REGISTRATION_SECRET is not set")
        return 2

    async def sign(request: httpx2.Request) -> None:
        body = request.content if request.method != "GET" else b""
        if os.environ.get("SMOKE_AUTH") == "webhooks":
            request.headers.update(webhook_headers(secret, body, f"msg_{uuid.uuid4().hex}"))
            return
        request.headers["Authorization"] = f"Bearer {secret}"
        request.headers["X-SimHours-Signature"] = signature_header(secret, body)

    async with httpx2.AsyncClient(timeout=30) as plain:
        health = await plain.get(f"{base}/healthz")
        unsigned = await plain.post(f"{base}/mcp", content=b"{}", headers={"content-type": "application/json"})
    print(f"healthz: {health.status_code}  unsigned call: {unsigned.status_code} (want 401)")

    tag = uuid.uuid4().hex[:8]
    order = {
        "order_id": f"smoke-order-{tag}",
        "run_id": f"smoke-run-{tag}",
        "kind": "new_product",
        "client_name": "Smoke Test Client",
        "request_text": "smoke test",
        "world": {"mcp_url": "http://127.0.0.1:9/mcp", "factory_token": "x", "app_token": "y"},
        "virtual_now": "2026-12-14T09:00:00Z",
    }
    ok = health.status_code == 200 and unsigned.status_code == 401
    async with httpx2.AsyncClient(event_hooks={"request": [sign]}, timeout=30) as http:
        async with Client(streamable_http_client(f"{base}/mcp", http_client=http)) as client:
            for name, args in [
                ("describe", {}),
                ("submit_order", order),
                ("submit_order", order),
                ("order_status", {"order_id": order["order_id"]}),
                ("deliver", {"product_id": "smoke", "request_id": f"smoke-req-{tag}", "kind": "ticket.created",
                             "virtual_now": "2026-12-14T10:00:00Z", "payload": {}}),
                ("deliver", {"product_id": "smoke", "request_id": f"smoke-req-{tag}", "kind": "ticket.created",
                             "virtual_now": "2026-12-14T10:00:00Z", "payload": {}}),
            ]:
                started = time.time()
                result = data(await client.call_tool(name, args))
                ok = ok and "error" not in result
                print(f"{name:13s} {1000 * (time.time() - started):7.1f} ms  {json.dumps(result)}")
    print("SMOKE OK" if ok else "SMOKE FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
