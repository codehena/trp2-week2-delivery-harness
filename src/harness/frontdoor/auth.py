"""Caller authentication for the front door.

Two signing schemes are accepted, both keyed with the registration (signing) secret:

1. The course brief's scheme:
       Authorization: Bearer <registration secret>
       X-SimHours-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256 of "<t>.<raw body>">   (RFC 2104)
2. Standard Webhooks (https://www.standardwebhooks.com), which the Sim Hours HTTPS transport sends:
       webhook-id: <message id>
       webhook-timestamp: <unix seconds>
       webhook-signature: v1,<base64 HMAC-SHA256 of "<id>.<timestamp>.<raw body>"> [v1,<...> ...]
   The key is the secret with any "whsec_" prefix removed and base64-decoded (the reference library's
   rule); the raw secret bytes are also tried, since a secret that is not base64 cannot be decoded.

Both signatures cover the raw request body, so the middleware reads the body before anything parses
it, checks it, and then replays the same bytes to the app behind it.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger("harness.auth")

SIGNATURE_HEADER = "x-simhours-signature"
WEBHOOK_ID_HEADER = "webhook-id"
WEBHOOK_TIMESTAMP_HEADER = "webhook-timestamp"
WEBHOOK_SIGNATURE_HEADER = "webhook-signature"
AUTH_HEADER_NAMES = ("authorization", SIGNATURE_HEADER, WEBHOOK_ID_HEADER, WEBHOOK_TIMESTAMP_HEADER, WEBHOOK_SIGNATURE_HEADER)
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


def webhook_keys(secret: str) -> list[bytes]:
    """Candidate HMAC keys for a Standard Webhooks secret, most likely first."""
    stripped = secret[len("whsec_"):] if secret.startswith("whsec_") else secret
    keys: list[bytes] = []
    try:
        keys.append(base64.b64decode(stripped, validate=True))
    except (binascii.Error, ValueError):
        pass
    for raw in (secret.encode(), stripped.encode()):
        if raw not in keys:
            keys.append(raw)
    return [key for key in keys if key]


def compute_webhook_signature(key: bytes, msg_id: str, timestamp: int | str, body: bytes) -> str:
    message = f"{msg_id}.{timestamp}.".encode() + body
    return base64.b64encode(hmac.new(key, message, hashlib.sha256).digest()).decode()


def webhook_headers(secret: str, body: bytes, msg_id: str = "msg_test", timestamp: int | None = None) -> dict[str, str]:
    """Build Standard Webhooks headers (used by tests and the smoke client)."""
    t = int(time.time()) if timestamp is None else timestamp
    signature = compute_webhook_signature(webhook_keys(secret)[0], msg_id, t, body)
    return {"webhook-id": msg_id, "webhook-timestamp": str(t), "webhook-signature": f"v1,{signature}"}


def verify_standard_webhook(
    *,
    secret: str,
    msg_id: str | None,
    timestamp: str | None,
    signature: str | None,
    body: bytes,
    tolerance_s: int,
    now: float | None = None,
) -> AuthResult:
    if not secret:
        return AuthResult(False, "harness has no registration secret configured")
    if not msg_id or not timestamp or not signature:
        return AuthResult(False, "incomplete webhook-id/webhook-timestamp/webhook-signature headers")
    timestamp = timestamp.strip()
    if not timestamp.isdigit():
        return AuthResult(False, "malformed webhook-timestamp")
    current = time.time() if now is None else now
    if abs(current - int(timestamp)) > tolerance_s:
        return AuthResult(False, "stale webhook-timestamp")
    candidates = []
    for part in signature.split():
        version, _, value = part.partition(",")
        if version == "v1" and value:
            candidates.append(value.strip())
    if not candidates:
        return AuthResult(False, "malformed webhook-signature")
    for key in webhook_keys(secret):
        expected = compute_webhook_signature(key, msg_id.strip(), timestamp, body)
        if any(hmac.compare_digest(expected.encode(), c.encode()) for c in candidates):
            return AuthResult(True)
    return AuthResult(False, "webhook signature mismatch")


def authenticate(
    *, secret: str, headers: dict[str, str], body: bytes, tolerance_s: int, now: float | None = None
) -> AuthResult:
    """Pick the scheme from the headers present; Standard Webhooks wins when its headers are there."""
    if any(name in headers for name in (WEBHOOK_ID_HEADER, WEBHOOK_TIMESTAMP_HEADER, WEBHOOK_SIGNATURE_HEADER)):
        return verify_standard_webhook(
            secret=secret,
            msg_id=headers.get(WEBHOOK_ID_HEADER),
            timestamp=headers.get(WEBHOOK_TIMESTAMP_HEADER),
            signature=headers.get(WEBHOOK_SIGNATURE_HEADER),
            body=body,
            tolerance_s=tolerance_s,
            now=now,
        )
    return verify_request(
        secret=secret,
        authorization=headers.get("authorization"),
        signature=headers.get(SIGNATURE_HEADER),
        body=body,
        tolerance_s=tolerance_s,
        now=now,
    )


class SimHoursAuthMiddleware:
    """Pure ASGI middleware: verify, then replay the buffered body downstream."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        secret_getter: Callable[[], str],
        tolerance_s: int,
        open_paths: Iterable[str] = ("/healthz",),
        open_prefixes: Iterable[str] = (),
        replay_cache_size: int = 5000,
    ):
        self.app = app
        self.secret_getter = secret_getter
        self.tolerance_s = tolerance_s
        self.open_paths = frozenset(open_paths)
        self.open_prefixes = tuple(open_prefixes)
        self.replay_cache_size = replay_cache_size
        # webhook-id -> recorded response, so a repeated message gets the first answer, not a second action.
        self._answers: OrderedDict[str, list[Message]] = OrderedDict()
        self._in_flight: dict[str, asyncio.Future[list[Message]]] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path") or ""
        if scope["type"] != "http" or path in self.open_paths or path.startswith(self.open_prefixes):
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
        result = authenticate(
            secret=self.secret_getter(), headers=headers, body=bytes(body), tolerance_s=self.tolerance_s
        )
        if not result.ok:
            present = [name for name in AUTH_HEADER_NAMES if name in headers] or ["none"]
            log.warning(
                "refused %s %s: %s (auth headers present: %s; user-agent: %s)",
                scope.get("method"),
                scope.get("path"),
                result.reason,
                ", ".join(present),
                headers.get("user-agent", "-"),
            )
            await _reject(send, 401, result.reason)
            return

        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        message_id = headers.get(WEBHOOK_ID_HEADER)
        if not message_id:
            await self.app(scope, replay, send)
            return
        key = f"{scope.get('method')} {path} {message_id}"
        if key in self._answers:
            log.info("repeated webhook-id %s: replaying the first answer", message_id)
            await _send_all(send, self._answers[key])
            return
        if key in self._in_flight:
            log.info("repeated webhook-id %s while the first is running: waiting for its answer", message_id)
            await _send_all(send, await asyncio.shield(self._in_flight[key]))
            return

        future: asyncio.Future[list[Message]] = asyncio.get_running_loop().create_future()
        self._in_flight[key] = future
        recorded: list[Message] = []

        async def record(message: Message) -> None:
            recorded.append(message)
            await send(message)

        try:
            await self.app(scope, replay, record)
        except BaseException as exc:
            future.set_exception(exc)
            future.exception()  # mark retrieved
            raise
        finally:
            self._in_flight.pop(key, None)
        status = next((m.get("status") for m in recorded if m["type"] == "http.response.start"), 500)
        future.set_result(recorded)
        if status < 500:  # a server error is not an answer worth repeating; let a retry try again
            self._answers[key] = recorded
            while len(self._answers) > self.replay_cache_size:
                self._answers.popitem(last=False)


async def _send_all(send: Send, messages: list[Message]) -> None:
    for message in messages:
        await send(message)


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
