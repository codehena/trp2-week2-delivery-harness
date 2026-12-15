import time

import httpx2

from harness.frontdoor.auth import compute_signature, parse_signature, signature_header, verify_request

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
