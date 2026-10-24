"""Forward signed SIP notifications; every org retains its own admission decision."""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import httpx
from fastapi import FastAPI, Request, Response
from openai import InvalidWebhookSignatureError, OpenAI

ROUTES = {
    "acme": "https://acme.hl.olatech.ai/webhook/live_sip",
    "stevinhk": "https://stevinhk.hl.olatech.ai/webhook/live_sip",
    "stevinus": "https://stevinus.hl.olatech.ai/webhook/live_sip",
}
MAX_BODY = 65536
SIGNATURE_HEADERS = ("webhook-id", "webhook-timestamp", "webhook-signature")
log = logging.getLogger("public_sip")


def destination(body: bytes) -> str:
    payload = json.loads(body)
    if not isinstance(payload, dict) or payload.get("type") not in {
        "live.transport.incoming", "live.call.incoming",
    }:
        raise ValueError("unsupported event")
    data = payload.get("data")
    if not isinstance(data, dict) or (
        payload["type"] == "live.transport.incoming" and data.get("type") != "sip"
    ):
        raise ValueError("unsupported transport")
    headers = data.get("sip_headers")
    if not isinstance(headers, list):
        raise ValueError("missing SIP headers")
    hints = [h.get("value") for h in headers if isinstance(h, dict)
             and str(h.get("name", "")).lower() == "x-hl-org"]
    if len(hints) > 1:
        raise ValueError("ambiguous destination")
    org = hints[0] if hints else "acme"
    if not isinstance(org, str) or org not in ROUTES:
        raise ValueError("unknown destination")
    return org


def create_app(secret: str, *, transport=None) -> FastAPI:
    if not secret or len(secret) < 20:
        raise ValueError("SIP signing secret is missing")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/readyz")
    async def ready():
        return {"ready": True}

    @app.post("/webhook/live_sip")
    async def incoming(request: Request):
        if request.url.query:
            return Response(status_code=400)
        body = bytearray()
        try:
            async with asyncio.timeout(5):
                async for chunk in request.stream():
                    body.extend(chunk)
                    if len(body) > MAX_BODY:
                        return Response(status_code=413)
        except TimeoutError:
            return Response(status_code=408)
        raw = bytes(body)
        try:
            # SDK verification makes no API requests and needs no call-control key.
            with OpenAI(api_key="webhook-verification-only") as verifier:
                verifier.webhooks.verify_signature(raw, dict(request.headers), secret=secret)
        except (InvalidWebhookSignatureError, ValueError, UnicodeError):
            return Response(status_code=401)
        try:
            org = destination(raw)
        except (ValueError, TypeError):
            return Response(status_code=422)
        headers = {name: request.headers[name] for name in SIGNATURE_HEADERS}
        headers["content-type"] = "application/json"
        try:
            async with httpx.AsyncClient(timeout=3, follow_redirects=False, transport=transport) as client:
                result = await client.post(ROUTES[org], content=raw, headers=headers)
        except httpx.HTTPError as exc:
            log.warning("SIP forwarding unavailable org=%s error=%s", org, type(exc).__name__)
            return Response(status_code=502)
        # Keep provider retry semantics; never expose downstream bodies or capability tokens.
        if 200 <= result.status_code < 300:
            log.info("SIP notification delivered org=%s", org)
            return Response(status_code=204)
        log.warning("SIP forwarding refused org=%s status=%s", org, result.status_code)
        return Response(status_code=502)

    return app


def app_factory():
    return create_app(Path("/run/secrets/phone_sip_webhook_secret").read_text().strip())
