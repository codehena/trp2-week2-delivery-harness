import time

import httpx2

from harness.frontdoor.auth import (
    authenticate,
    compute_signature,
    parse_signature,
    signature_header,
    verify_request,
    webhook_headers,
)

from .conftest import SECRET, mcp_client, payload

BODY = b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}'


def check(**overrides):
    args = dict(
        secret=SECRET,
        authorization=f"Bearer {SECRET}",
        signature=signature_header(SECRET, BODY),
        body=BODY,
        tolerance_s=300,
    )
    args.update(overrides)
    return verify_request(**args)


def test_signature_matches_spec_definition():
    import hashlib
    import hmac

    expected = hmac.new(SECRET.encode(), b"1700000000." + BODY, hashlib.sha256).hexdigest()
    assert compute_signature(SECRET, 1700000000, BODY) == expected
    assert parse_signature(f"t=1700000000,v1={expected}") == ("1700000000", [expected])


def test_valid_request_passes():
    assert check().ok


def test_wrong_bearer_refused():
    assert check(authorization="Bearer nope").reason == "bad or missing bearer token"
    assert not check(authorization=None).ok


def test_tampered_body_refused():
    assert check(body=BODY + b" ").reason == "signature mismatch"


def test_wrong_key_refused():
    assert check(signature=signature_header("other-secret", BODY)).reason == "signature mismatch"


def test_stale_and_future_timestamps_refused():
    old = int(time.time()) - 301
    assert check(signature=signature_header(SECRET, BODY, old)).reason == "stale signature timestamp"
    future = int(time.time()) + 301
    assert check(signature=signature_header(SECRET, BODY, future)).reason == "stale signature timestamp"


def test_missing_or_malformed_signature_refused():
    assert check(signature=None).reason == "missing X-SimHours-Signature"
    assert check(signature="garbage").reason == "malformed X-SimHours-Signature"


def test_no_secret_configured_refuses_everything():
    assert not check(secret="").ok


async def test_http_unsigned_call_gets_401(running):
    async with httpx2.AsyncClient() as http:
        response = await http.post(f"{running.url}/mcp", content=BODY, headers={"content-type": "application/json"})
    assert response.status_code == 401


async def test_http_healthz_is_open(running):
    async with httpx2.AsyncClient() as http:
        response = await http.get(f"{running.url}/healthz")
    assert response.status_code == 200 and response.json()["ok"] is True


async def test_signed_mcp_call_works(running):
    async with mcp_client(running.url) as client:
        result = await client.call_tool("describe", {})
    data = payload(result)
    assert data["contract_version"] == "1"
    assert data["harnesses"] == ["trp2-builder-loop"]


# --- Standard Webhooks (Sim Hours HTTPS transport) ---

WHSEC = "whsec_" + __import__("base64").b64encode(b"sim-hours-signing-key-32-bytes!!").decode()


def webhook_check(secret=SECRET, body=BODY, headers=None, **kw):
    return authenticate(secret=secret, headers=headers if headers is not None else webhook_headers(secret, BODY), body=body, tolerance_s=300, **kw)


def test_webhook_signature_matches_spec_definition():
    import base64
    import hashlib
    import hmac

    key = b"sim-hours-signing-key-32-bytes!!"
    expected = base64.b64encode(hmac.new(key, b"msg_1.1700000000." + BODY, hashlib.sha256).digest()).decode()
    headers = webhook_headers(WHSEC, BODY, "msg_1", 1700000000)
    assert headers["webhook-signature"] == f"v1,{expected}"
    assert authenticate(secret=WHSEC, headers=headers, body=BODY, tolerance_s=300, now=1700000000).ok


def test_webhook_valid_without_bearer_passes():
    assert webhook_check().ok
    assert webhook_check(secret=WHSEC, headers=webhook_headers(WHSEC, BODY)).ok


def test_webhook_raw_secret_key_accepted():
    """A secret that is not base64 is used as raw bytes."""
    import base64
    import hashlib
    import hmac

    secret = "plain secret!"
    t = str(int(time.time()))
    sig = base64.b64encode(hmac.new(secret.encode(), f"m.{t}.".encode() + BODY, hashlib.sha256).digest()).decode()
    headers = {"webhook-id": "m", "webhook-timestamp": t, "webhook-signature": f"v1,{sig}"}
    assert webhook_check(secret=secret, headers=headers).ok


def test_webhook_multiple_signatures_any_may_match():
    good = webhook_headers(SECRET, BODY)
    good["webhook-signature"] = "v1,AAAA " + good["webhook-signature"]
    assert webhook_check(headers=good).ok


def test_webhook_tampered_or_wrong_key_refused():
    assert webhook_check(body=BODY + b" ").reason == "webhook signature mismatch"
    assert webhook_check(headers=webhook_headers("other", BODY)).reason == "webhook signature mismatch"


def test_webhook_stale_missing_malformed_refused():
    old = webhook_headers(SECRET, BODY, timestamp=int(time.time()) - 301)
    assert webhook_check(headers=old).reason == "stale webhook-timestamp"
    partial = webhook_headers(SECRET, BODY)
    del partial["webhook-id"]
    assert not webhook_check(headers=partial).ok
    bad = webhook_headers(SECRET, BODY)
    bad["webhook-signature"] = "v2,xyz"
    assert webhook_check(headers=bad).reason == "malformed webhook-signature"
    assert not webhook_check(secret="", headers=webhook_headers(SECRET, BODY)).ok


def test_neither_scheme_refused():
    assert authenticate(secret=SECRET, headers={}, body=BODY, tolerance_s=300).reason == "bad or missing bearer token"


async def test_webhook_signed_mcp_call_works(running):
    async with mcp_client(running.url, scheme="webhooks") as client:
        result = await client.call_tool("describe", {})
    assert payload(result)["contract_version"] == "1"
