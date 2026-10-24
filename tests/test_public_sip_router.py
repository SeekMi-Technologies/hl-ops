"""The shared-project route must preserve authentication and one destination per event."""
import base64
import hashlib
import hmac
import importlib.util
import json
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

spec = importlib.util.spec_from_file_location("sip_router", Path(__file__).parents[1] / "services/public-sip/router.py")
router = importlib.util.module_from_spec(spec)
spec.loader.exec_module(router)
KEY = b"test-only-webhook-signing-key-32bytes"
SECRET = "whsec_" + base64.b64encode(KEY).decode()


def event(org=None):
    headers = [{"name": "x-hl-admission", "value": "one-use-capability"}]
    if org is not None:
        headers.append({"name": "X-HL-Org", "value": org})
    return {"id": "evt_fixture", "type": "live.transport.incoming", "data": {
        "type": "sip", "session_id": "session_fixture", "sip_headers": headers}}


def signature(raw, timestamp=None):
    stamp = str(int(time.time()) if timestamp is None else timestamp)
    digest = hmac.new(KEY, b"wh_fixture." + stamp.encode() + b"." + raw, hashlib.sha256).digest()
    return {"webhook-id": "wh_fixture", "webhook-timestamp": stamp,
            "webhook-signature": "v1," + base64.b64encode(digest).decode()}


@pytest.mark.parametrize("org", [None, "stevinhk", "stevinus"])
def test_signed_event_reaches_exactly_one_allowlisted_destination_unchanged(org):
    raw = json.dumps(event(org)).encode()
    signed = signature(raw)
    seen = []
    def target(request):
        seen.append(request)
        assert str(request.url) == router.ROUTES[org or "acme"]
        assert request.content == raw
        assert all(request.headers[key] == value for key, value in signed.items())
        return httpx.Response(200)
    with TestClient(router.create_app(SECRET, transport=httpx.MockTransport(target))) as client:
        assert client.post("/webhook/live_sip", content=raw, headers=signed).status_code == 204
    assert len(seen) == 1


@pytest.mark.parametrize("case,expected", [("unsigned", 401), ("tamper", 401), ("old", 401),
    ("unknown", 422), ("duplicate", 422), ("foreign_url", 422), ("wrong_event", 422),
    ("query", 400), ("large", 413)])
def test_untrusted_or_ambiguous_event_never_reaches_a_destination(case, expected):
    payload = event("stevinus")
    if case == "unknown": payload["data"]["sip_headers"][-1]["value"] = "otherorg"
    if case == "foreign_url": payload["data"]["sip_headers"][-1]["value"] = "https://evil.test"
    if case == "duplicate": payload["data"]["sip_headers"].append({"name": "x-hl-org", "value": "acme"})
    if case == "wrong_event": payload["type"] = "response.completed"
    raw = json.dumps(payload).encode()
    signed = signature(raw, 0 if case == "old" else None)
    if case == "tamper": raw += b" "
    if case == "unsigned": signed = {}
    if case == "large": raw = b"x" * (router.MAX_BODY + 1)
    def target(request):
        pytest.fail("invalid request was forwarded")
    with TestClient(router.create_app(SECRET, transport=httpx.MockTransport(target))) as client:
        path = "/webhook/live_sip" + ("?route=acme" if case == "query" else "")
        assert client.post(path, content=raw, headers=signed).status_code == expected


@pytest.mark.parametrize("failure", [302, 401, 503, "timeout"])
def test_delivery_failure_returns_retryable_response_without_body_or_redirect(failure):
    raw = json.dumps(event("stevinus")).encode()
    seen = []
    def target(request):
        seen.append(request)
        if failure == "timeout": raise httpx.ReadTimeout("sensitive-detail")
        return httpx.Response(failure, headers={"location": "https://evil.test"}, text="sensitive-detail")
    with TestClient(router.create_app(SECRET, transport=httpx.MockTransport(target))) as client:
        response = client.post("/webhook/live_sip", content=raw, headers=signature(raw))
    assert response.status_code == 502 and response.content == b""
    assert len(seen) == 1
