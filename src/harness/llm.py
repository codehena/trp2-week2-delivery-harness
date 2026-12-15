"""Model access for the harness: one OpenAI-compatible chat client.

Where the address comes from, in order:
  1. the order's model_gateway (Sim Hours meters cost per delivery itself),
  2. SIMHOURS_MODEL_OPENAI_BASE_URL + SIMHOURS_MODEL_API_KEY (the sandbox),
  3. HARNESS_LLM_BASE_URL + HARNESS_LLM_API_KEY / OPENROUTER_API_KEY (local, OpenRouter).
Models are chosen per role in routing (HARNESS_MODEL_<ROLE>), never hard-coded in a stage.
Every call returns its usage so the ledger can record tokens and cost.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

OPENROUTER = "https://openrouter.ai/api/v1"


@dataclass(frozen=True)
class Endpoint:
    base_url: str
    api_key: str
    source: str
    extra_headers: dict[str, str] = field(default_factory=dict)


@dataclass
class Usage:
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    seconds: float = 0.0
    calls: int = 0

    def add(self, other: Usage) -> None:
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.cost_usd += other.cost_usd
        self.seconds += other.seconds
        self.calls += other.calls


def endpoint_for(model_gateway: dict[str, Any] | None = None) -> Endpoint | None:
    gw = model_gateway or {}
    gw_url = gw.get("openai_base_url") or gw.get("openai_url") or gw.get("base_url") or gw.get("url")
    gw_key = gw.get("api_key") or gw.get("key") or gw.get("token")
    if gw_url and gw_key:
        return Endpoint(str(gw_url).rstrip("/"), str(gw_key), "model_gateway")
    env = os.environ
    if env.get("SIMHOURS_MODEL_OPENAI_BASE_URL") and env.get("SIMHOURS_MODEL_API_KEY"):
        return Endpoint(env["SIMHOURS_MODEL_OPENAI_BASE_URL"].rstrip("/"), env["SIMHOURS_MODEL_API_KEY"], "sandbox")
    key = env.get("HARNESS_LLM_API_KEY") or env.get("OPENROUTER_API_KEY")
    if key:
        return Endpoint((env.get("HARNESS_LLM_BASE_URL") or OPENROUTER).rstrip("/"), key, "local")
    return None


def model_for(role: str, default: str | None = None) -> str | None:
    return os.environ.get(f"HARNESS_MODEL_{role.upper()}") or os.environ.get("HARNESS_MODEL_DEFAULT") or default


async def chat_json(
    endpoint: Endpoint, model: str, system: str, user: str, *, timeout_s: float = 90.0, temperature: float = 0
) -> tuple[dict[str, Any], Usage]:
    body = {
        "model": model,
        "temperature": temperature,
        "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "usage": {"include": True},  # OpenRouter reports cost when asked
    }
    started = time.time()
    async with httpx.AsyncClient(timeout=timeout_s) as http:
        response = await http.post(
            f"{endpoint.base_url}/chat/completions",
            json=body,
            headers={"Authorization": f"Bearer {endpoint.api_key}", **endpoint.extra_headers},
        )
        response.raise_for_status()
        data = response.json()
    raw_usage = data.get("usage") or {}
    usage = Usage(
        model=model,
        prompt_tokens=int(raw_usage.get("prompt_tokens") or 0),
        completion_tokens=int(raw_usage.get("completion_tokens") or 0),
        cost_usd=float(raw_usage.get("cost") or 0.0),
        seconds=round(time.time() - started, 3),
        calls=1,
    )
    content = data["choices"][0]["message"]["content"] or ""
    match = re.search(r"\{.*\}", content, re.S)
    return json.loads(match.group(0) if match else content), usage
