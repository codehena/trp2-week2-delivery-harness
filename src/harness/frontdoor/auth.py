"""Caller authentication for the front door.

Sim Hours sends every call with:
    Authorization: Bearer <registration secret>
    X-SimHours-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256 of "<t>.<raw body>">   (RFC 2104)

The signature covers the raw request body, so the middleware reads the body before anything parses
it, checks it, and then replays the same bytes to the app behind it.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger("harness.auth")

SIGNATURE_HEADER = "x-simhours-signature"
MAX_BODY_BYTES = 4 * 1024 * 1024


def compute_signature(secret: str, timestamp: int | str, body: bytes) -> str:
    message = f"{timestamp}.".encode() + body
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def signature_header(secret: str, body: bytes, timestamp: int | None = None) -> str:
    """Build the header the way Sim Hours does (used by tests and the smoke client)."""
    t = int(time.time()) if timestamp is None else timestamp
    return f"t={t},v1={compute_signature(secret, t, body)}"


def parse_signature(header: str) -> tuple[str | None, list[str]]:
    timestamp: str | None = None
    signatures: list[str] = []
    for part in header.split(","):
        key, sep, value = part.strip().partition("=")
        if not sep:
            continue
        if key == "t":
            timestamp = value.strip()
        elif key == "v1":
            signatures.append(value.strip().lower())
    return timestamp, signatures


@dataclass(frozen=True)
class AuthResult:
    ok: bool
    reason: str = "ok"


def verify_request(
    *,
    secret: str,
    authorization: str | None,
    signature: str | None,
    body: bytes,
    tolerance_s: int,
    now: float | None = None,
) -> AuthResult:
    if not secret:
        return AuthResult(False, "harness has no registration secret configured")
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(token.strip().encode(), secret.encode()):
        return AuthResult(False, "bad or missing bearer token")
    if not signature:
        return AuthResult(False, "missing X-SimHours-Signature")
    timestamp, candidates = parse_signature(signature)
    if timestamp is None or not timestamp.isdigit() or not candidates:
        return AuthResult(False, "malformed X-SimHours-Signature")
    current = time.time() if now is None else now
    if abs(current - int(timestamp)) > tolerance_s:
        return AuthResult(False, "stale signature timestamp")
    expected = compute_signature(secret, timestamp, body)
    if not any(hmac.compare_digest(expected, candidate) for candidate in candidates):
        return AuthResult(False, "signature mismatch")
    return AuthResult(True)


class SimHoursAuthMiddleware:
    """Pure ASGI middleware: verify, then replay the buffered body downstream."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        secret_getter: Callable[[], str],
        tolerance_s: int,
        open_paths: Iterable[str] = ("/healthz",),
    ):
        self.app = app
        self.secret_getter = secret_getter
        self.tolerance_s = tolerance_s
        self.open_paths = frozenset(open_paths)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") in self.open_paths:
            await self.app(scope, receive, send)
            return

        body = bytearray()
        more = True
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            if len(body) > MAX_BODY_BYTES:
                await _reject(send, 413, "request body too large")
                return
            more = message.get("more_body", False)

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        result = verify_request(
            secret=self.secret_getter(),
            authorization=headers.get("authorization"),
            signature=headers.get(SIGNATURE_HEADER),
            body=bytes(body),
            tolerance_s=self.tolerance_s,
        )
        if not result.ok:
            log.warning("refused %s %s: %s", scope.get("method"), scope.get("path"), result.reason)
            await _reject(send, 401, result.reason)
            return

        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


async def _reject(send: Send, status: int, reason: str) -> None:
    payload = json.dumps({"error": reason}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())],
        }
    )
    await send({"type": "http.response.body", "body": payload})
