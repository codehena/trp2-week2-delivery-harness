"""Runs released versions as processes and forwards deliveries to them.

Each version runs from its own release folder on its own port; versions of a product share one data
folder, so a ticket waiting for approval under v1 is finished by v2 after a switch. Blue-green:
start green, wait for /healthz, switch the live pointer (one assignment), let blue drain, stop blue.
No Docker: the sandbox runs the apps inside the same container.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from harness.traffic.router import LiveTarget

log = logging.getLogger("harness.deploy")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@dataclass
class AppProcess:
    product_id: str
    version: str
    port: int
    release_dir: Path
    process: asyncio.subprocess.Process
    log_path: Path
    in_flight: int = 0
    started_at: float = field(default_factory=time.time)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


class Supervisor:
    def __init__(self, request_timeout_s: float):
        self.request_timeout_s = request_timeout_s
        self.running: dict[tuple[str, str], AppProcess] = {}
        self._http = httpx.AsyncClient(timeout=request_timeout_s)

    async def start(
        self, product_id: str, version: str, release_dir: Path, env: dict[str, str], module: str, health_timeout_s=40.0
    ) -> AppProcess:
        key = (product_id, version)
        if key in self.running and self.running[key].process.returncode is None:
            return self.running[key]
        port = free_port()
        log_path = release_dir.parent.parent / "logs" / f"{version}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        child_env = {
            **os.environ,
            **env,
            "APP_PORT": str(port),
            "APP_VERSION": version,
            "PYTHONPATH": str(release_dir),
            "PYTHONUNBUFFERED": "1",
        }
        handle = log_path.open("ab")
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", module, cwd=str(release_dir), env=child_env, stdout=handle, stderr=handle
        )
        app = AppProcess(product_id, version, port, release_dir, process, log_path)
        deadline = time.time() + health_timeout_s
        while time.time() < deadline:
            if process.returncode is not None:
                raise RuntimeError(f"{product_id} {version} exited with {process.returncode}; see {log_path}")
            if await self.healthy(app):
                self.running[key] = app
                log.info("%s %s healthy on port %d", product_id, version, port)
                return app
            await asyncio.sleep(0.1)
        process.kill()
        raise RuntimeError(f"{product_id} {version} did not become healthy; see {log_path}")

    async def healthy(self, app: AppProcess) -> bool:
        try:
            response = await self._http.get(f"{app.url}/healthz", timeout=2)
            return response.status_code == 200 and response.json().get("version") == app.version
        except (httpx.HTTPError, ValueError):
            return False

    def target(self, app: AppProcess) -> LiveTarget:
        async def handler(delivery: dict[str, Any]) -> dict[str, Any]:
            app.in_flight += 1
            try:
                response = await self._http.post(f"{app.url}/deliver", json=delivery, timeout=self.request_timeout_s)
                response.raise_for_status()
                return response.json()
            finally:
                app.in_flight -= 1

        return LiveTarget(app.version, handler)

    async def retire(self, app: AppProcess, drain_s: float = 120.0) -> None:
        """Stop a version once it has no request in flight (or after drain_s)."""
        deadline = time.time() + drain_s
        while app.in_flight > 0 and time.time() < deadline:
            await asyncio.sleep(0.5)
        await asyncio.sleep(2)  # let a response that just finished leave the socket
        if app.process.returncode is None:
            app.process.terminate()
            try:
                await asyncio.wait_for(app.process.wait(), 10)
            except TimeoutError:
                app.process.kill()
        self.running.pop((app.product_id, app.version), None)
        log.info("%s %s retired", app.product_id, app.version)

    async def stop_all(self) -> None:
        for app in list(self.running.values()):
            if app.process.returncode is None:
                app.process.terminate()
        await self._http.aclose()
