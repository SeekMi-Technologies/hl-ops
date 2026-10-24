#!/usr/bin/env python3
"""Synthetic signed admission and read-only phone-pipeline probes; no carrier call."""
import asyncio
import concurrent.futures
import json
import time
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET


class ReadOnlyGrants:
    """Narrow actual role grants for this disposable probe; never edit stored policy."""
    def __init__(self, actual, denied):
        self.actual, self.denied = actual, denied

    def grants(self, role):
        actual = self.actual.grants(role)
        return {**self.denied, **{key: actual.get(key, self.denied[key])
                for key in ("agent:use", "data:read", "memory:recall")}}


def admit(settings, sid, caller):
    from twilio.request_validator import RequestValidator
    params = {"AccountSid": settings.twilio_account_sid, "To": settings.phone_number,
              "From": caller, "CallSid": sid, "Direction": "inbound"}
    url = settings.phone_public_origin + "/api/phone/incoming"
    signature = RequestValidator(settings.twilio_auth_token).compute_signature(url, params)
    request = urllib.request.Request(url, data=urllib.parse.urlencode(params).encode(), headers={
        "User-Agent": "curl/8.0", "Content-Type": "application/x-www-form-urlencoded",
        "X-Twilio-Signature": signature})
    with urllib.request.urlopen(request, timeout=15) as response:
        xml = ET.fromstring(response.read())
    dial, sip = xml.find("Dial"), xml.find("Dial/Sip")
    if dial is None or dial.get("timeLimit") != "600" or sip is None:
        raise RuntimeError("Signed public admission or 600-second carrier budget failed")
    headers = urllib.parse.parse_qs(urllib.parse.urlsplit(sip.text).query)
    if headers.get("x-hl-org") != [settings.org]:
        raise RuntimeError("Public routing metadata mismatch")
    return headers["x-hl-admission"][0]


async def run():
    from hidden_layer.app import App
    from hidden_layer.access import rbac
    from hidden_layer.channels.base import InboundMessage
    from hidden_layer.channels.voice import public_phone
    from hidden_layer.tools import mcp_runtime
    from hidden_layer.runtime.pipeline import Pipeline
    from hidden_layer.trace import flush_tracing
    root = App.create()
    settings = root.settings
    if settings.org not in {"stevinhk", "stevinus"} or settings.phone_access_mode != "public":
        raise RuntimeError("Only the two public demos may be probed")
    root.enable_tracing()
    pipeline = Pipeline(settings, root.pool, root.long_term,
        rbac=ReadOnlyGrants(root.rbac, rbac.seed_grants("operator-probe-read-only")),
        model_prefs=root.model_prefs, resources=root.resources)
    sids = ["CA" + uuid.uuid4().hex for _ in range(11)]
    tokens = []
    summary = {"org": settings.org, "synthetic_admissions": 0, "turns": []}
    try:
        for sid in sids[:6]:
            tokens.append(await asyncio.to_thread(admit, settings, sid, "+12025550123"))
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            tokens.extend(pool.map(lambda sid: admit(settings, sid, "+12025550123"), sids[6:8]))
        for sid, caller in zip(sids[8:], ("anonymous", "unknown", "")):
            tokens.append(await asyncio.to_thread(admit, settings, sid, caller))
        summary["synthetic_admissions"] = len(tokens)
        sid, session = sids[-1], "operator-probe-" + uuid.uuid4().hex
        row = public_phone.consume_sip(root, tokens[-1], session)
        speaker = public_phone.speaker_id(row["call_sid"])
        try:
            public_phone.authorize_sip(root, sid, "different-session")
            raise RuntimeError("Cross-session public authorization was accepted")
        except public_phone.PhoneError:
            summary["cross_session_denied"] = True
        for other in sids[:-1]:
            public_phone.end(root, other, "operator_probe")
        endpoints = mcp_runtime.endpoints(root.resources, root.resources.driver("mcp"))
        if not any(t.name == "get_restaurant_info" for e in endpoints for t in e.tools):
            summary["tool_probe"] = "skipped_no_restaurant_tool_connected"
        else:
            class Progress:
                def __init__(self): self.tools = set()
                async def step(self, step):
                    if step.kind == "tool" and step.state == "done": self.tools.add(step.name)
            for turn in range(3):
                public_phone.authorize_sip(root, sid, session)
                progress, started = Progress(), time.monotonic()
                msg = InboundMessage(chat_id="phone:" + speaker, sender_id=speaker,
                    source="phone", identity_kind="person",
                    text="Look up the connected restaurant's current name and address. "
                         "Perform a fresh read only; do not create or change anything.",
                    metadata={"chat_type": "dm", "call_sid": sid, "operator_probe": True},
                    progress=progress)
                result = await asyncio.wait_for(pipeline.handle_inbound(msg), timeout=120)
                summary["turns"].append({"turn": turn + 1, "trace_id": result.trace_id,
                    "tools": sorted(progress.tools), "seconds": round(time.monotonic() - started, 2),
                    "approval_pending": result.confirm is not None})
                if result.confirm is not None or "get_restaurant_info" not in progress.tools:
                    raise RuntimeError("A repeated read-only restaurant lookup did not complete")
            summary["tool_probe"] = "three_read_requests_returned"
            summary["requires_trace_verification"] = True
    finally:
        for sid in sids:
            public_phone.end(root, sid, "operator_probe")
        try:
            await asyncio.wait_for(pipeline.drain(), timeout=30)
        finally:
            flush_tracing()
            root.pool.close()
            print(json.dumps(summary, sort_keys=True), flush=True)


if __name__ == "__main__":
    asyncio.run(run())
