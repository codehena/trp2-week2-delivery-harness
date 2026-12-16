"""Client for the Sim Hours world (an MCP server at world.mcp_url).

The factory token is for asking people, the practice services and marking builds complete; the app
token is for the live services. How the token is presented is not stated in the brief: we send it as
a Bearer header and can add it as an argument if the contract check shows that is expected.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

log = logging.getLogger("harness.world")


class WorldError(RuntimeError):
    pass


def unwrap_envelope(tool: str, payload: Any) -> Any:
    """Sim Hours answers {"ok", "data", "error", "grade"}: return data, or raise with the error code."""
    if isinstance(payload, dict) and "ok" in payload and ("data" in payload or "error" in payload):
        if payload.get("ok") is False:
            error = payload.get("error") or {}
            if isinstance(error, dict):
                raise WorldError(f"{tool} error: {error.get('code', 'error')}: {error.get('message', '')}")
            raise WorldError(f"{tool} error: {error}")
        payload = payload.get("data")
    if isinstance(payload, dict) and "response" in payload and "tool" in payload and "replayed" in payload:
        # Service tools answer {"status", "replayed", "response", "tool"}: the response is the data, unless
        # status says the call was refused ({"status": "error", "response": {"error": "line_unknown"}}).
        if str(payload.get("status", "ok")).lower() not in ("ok", "success", "done"):
            inner = payload.get("response")
            code = inner.get("error") or inner.get("code") if isinstance(inner, dict) else inner
            raise WorldError(f"{tool} error: {code or payload.get('status')}")
        return payload["response"]
    return payload


def _result_payload(result: Any) -> Any:
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        return structured
    texts = [block.text for block in (result.content or []) if getattr(block, "type", None) == "text"]
    joined = "\n".join(texts)
    try:
        return json.loads(joined)
    except (json.JSONDecodeError, ValueError):
        return joined


class WorldClient:
    def __init__(self, mcp_url: str, token: str, *, timeout_s: float = 30.0):
        self.mcp_url = mcp_url
        self.token = token
        self.timeout_s = timeout_s
        self.schemas: dict[str, dict[str, Any]] | None = None

    async def call_fitted(self, tool: str, arguments: dict[str, Any]) -> Any:
        """Call with only the arguments the tool's schema declares (all of them if it declares none)."""
        if self.schemas is None:
            try:
                self.schemas = {t["name"]: t.get("inputSchema") or {} for t in await self.list_tools()}
            except Exception:  # noqa: BLE001 - fall back to sending everything
                self.schemas = {}
        props = (self.schemas.get(tool) or {}).get("properties") or {}
        fitted = {k: v for k, v in arguments.items() if v is not None and (not props or k in props)}
        return await self.call(tool, fitted)

    async def call(self, tool: str, arguments: dict[str, Any] | None = None) -> Any:
        headers = {"Authorization": f"Bearer {self.token}"}
        async with httpx2.AsyncClient(headers=headers, timeout=self.timeout_s) as http:
            async with Client(
                streamable_http_client(self.mcp_url, http_client=http), read_timeout_seconds=self.timeout_s
            ) as client:
                result = await client.call_tool(tool, arguments or {})
        payload = _result_payload(result)
        if getattr(result, "is_error", False):
            raise WorldError(f"{tool} failed: {payload}")
        return unwrap_envelope(tool, payload)

    async def list_tools(self) -> list[dict[str, Any]]:
        headers = {"Authorization": f"Bearer {self.token}"}
        async with httpx2.AsyncClient(headers=headers, timeout=self.timeout_s) as http:
            async with Client(streamable_http_client(self.mcp_url, http_client=http)) as client:
                listed = await client.list_tools()
        return [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in listed.tools]
