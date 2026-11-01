"""Synthetic PCM through signed admission and the deployed recorder; no model session."""
import array
import asyncio
import base64
import hashlib
import json
import math
import os
import sys
import urllib.parse
import urllib.request
import uuid
from types import SimpleNamespace
from xml.etree import ElementTree


def signed_admission(settings, sid):
    from twilio.request_validator import RequestValidator
    params = {"AccountSid": settings.twilio_account_sid, "To": settings.phone_number,
              "From": "anonymous", "CallSid": sid, "Direction": "inbound"}
    url = settings.phone_public_origin + "/api/phone/incoming"
    signature = RequestValidator(settings.twilio_auth_token).compute_signature(url, params)
    req = urllib.request.Request(url, data=urllib.parse.urlencode(params).encode(), headers={
        "User-Agent": "curl/8.0", "Content-Type": "application/x-www-form-urlencoded",
        "X-Twilio-Signature": signature})
    with urllib.request.urlopen(req, timeout=20) as response:
        xml = ElementTree.fromstring(response.read())
    dial, target = xml.find("Dial"), xml.find("Dial/Sip")
    if dial is None or dial.get("timeLimit") != "600" or target is None:
        raise RuntimeError("Signed public admission failed")
    headers = urllib.parse.parse_qs(urllib.parse.urlsplit(target.text).query)
    if headers.get("x-hl-org") != [settings.org]:
        raise RuntimeError("Signed admission routed to another org")
    return headers["x-hl-admission"][0]


def tone(frames, frequency):
    samples = array.array("h", (int(1000 * math.sin(2 * math.pi * frequency * i / 24000)) for i in range(frames)))
    if sys.byteorder != "little":
        samples.byteswap()
    return samples.tobytes()


async def verify(root):
    from hidden_layer.channels.voice import public_phone
    from hidden_layer.channels.voice.gpt_live.sip import PublicSipLiveBridge
    sid = "CA" + uuid.uuid4().hex
    session = "synthetic-recording-" + uuid.uuid4().hex
    token = signed_admission(root.settings, sid)
    public_phone.consume_sip(root, token, session)
    incoming, outgoing = tone(144000, 440), tone(12000, 660)

    class ReflectedAudio:
        def __init__(self):
            self.events = iter([
                {"type": "session.started"},
                {"type": "session.input_audio.append", "audio": base64.b64encode(incoming).decode()},
                {"type": "session.output_audio.delta", "delta": base64.b64encode(outgoing).decode()},
            ])

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return json.dumps(next(self.events))
            except StopIteration:
                raise StopAsyncIteration from None

    class VerificationBridge(PublicSipLiveBridge):
        async def _session(self):
            await self._authorize()
            self._openai = ReflectedAudio()
            await self._pump_live()
            self.end_reason = "synthetic_audio_verification"

    async def unused_handler(*args):
        raise RuntimeError("Synthetic audio verification must not invoke the agent")

    bridge = VerificationBridge(root=root, control=None, call_sid=sid, stream_sid=session,
        person_id=public_phone.speaker_id(sid), handler=unused_handler, session_id=session,
        trace_name="voice_recording_verification", source="synthetic_recording_verification")
    try:
        await bridge.run()
        with root.pool.connection() as conn:
            rows = conn.execute("SELECT direction,sequence,frames,content,content_hash,langfuse_media "
                                "FROM public_phone_audio_chunks WHERE call_sid=%s ORDER BY direction,sequence", (sid,)).fetchall()
            retained = conn.execute("SELECT audio_retained FROM public_phone_calls WHERE call_sid=%s", (sid,)).fetchone()["audio_retained"]
            members = conn.execute("SELECT count(*) AS n FROM phone_live_calls WHERE call_sid=%s", (sid,)).fetchone()["n"]
        if [(r["direction"], r["sequence"], r["frames"]) for r in rows] != [
            ("input", 0, 120000), ("input", 1, 24000), ("output", 0, 12000)]:
            raise RuntimeError("Synthetic audio segment counts do not match")
        if not retained or members or any(not r["langfuse_media"] for r in rows):
            raise RuntimeError("Public retention, isolation or media export failed")
        if any(hashlib.sha256(bytes(r["content"])).hexdigest() != r["content_hash"] for r in rows):
            raise RuntimeError("Stored audio checksum mismatch")
        if b"".join(bytes(r["content"])[44:] for r in rows if r["direction"] == "input") != incoming:
            raise RuntimeError("Retained caller PCM mismatch")
        if bytes(rows[-1]["content"])[44:] != outgoing:
            raise RuntimeError("Retained assistant PCM mismatch")
        recorder = bridge._recorder
        if recorder.stored != 3 or recorder.exported != 3 or not bridge._trace_id:
            raise RuntimeError("Trace recording counters do not match retained media")
        return {"org": root.settings.org, "kind": "synthetic_audio_verification",
                "call_sid": sid, "trace_id": bridge._trace_id, "audio_segments": recorder.stored,
                "audio_exported": recorder.exported, "caller_seconds": 6, "assistant_seconds": 0.5,
                "checksum_verified": True, "public_isolation_verified": True}
    finally:
        public_phone.end(root, sid, "operator_probe")


def main():
    from hidden_layer import db, trace
    from hidden_layer.config import Settings
    settings = Settings(_env_file=None)
    if (settings.org not in {"stevinhk", "stevinus"} or settings.org != sys.argv[1]
            or settings.phone_access_mode != "public" or not settings.realtime_audio_recording_enabled
            or os.environ.get("HL_BUILD_SHA") != sys.argv[2]):
        raise RuntimeError("Public audio verification requires the exact enabled deployment")
    trace.init_tracing(settings)
    root = SimpleNamespace(settings=settings, pool=db.pg_pool(settings))
    try:
        summary = asyncio.run(verify(root))
        trace.flush_tracing()
        print(json.dumps(summary), flush=True)
    finally:
        root.pool.close()


if __name__ == "__main__":
    main()
