import asyncio
import hashlib
import json
import subprocess
from datetime import UTC, datetime, timedelta

import httpx

from collector import MAX_LOG_LINES, collect, diagnostic_event
from server import create_app

APPROVAL = "0123456789abcdef0123456789abcdef"
SENSITIVE = "someone@example.test xoxb-fixture translated transcript"
TOKEN = "test-token-not-used-in-production-01234567890123456789"


def log_line(timestamp: str, module: str, level: str, message: str) -> str:
    return (
        f"{timestamp} 2026-11-25 23:18:54.083 | {level:<8} | "
        f"hidden_layer.{module}:handle:100 - {message}"
    )


def test_event_projection_has_only_allowlisted_fields():
    timestamp = "2026-11-25T23:18:54.083595132Z"
    approval = log_line(timestamp, "runtime.approval_flow", "INFO",
                        f"Pipeline: paused for approval {APPROVAL} (['send_message'], escalated) {SENSITIVE}")
    feishu = log_line(timestamp, "channels.feishu", "ERROR", SENSITIVE)
    assert diagnostic_event(approval) == {
        "timestamp": "2026-11-25T23:18:54Z", "level": "INFO",
        "event": "approval_requested", "approval_id": APPROVAL, "tool": "send_message",
    }
    assert diagnostic_event(feishu) == {
        "timestamp": "2026-11-25T23:18:54Z", "level": "ERROR", "event": "feishu",
    }
    assert diagnostic_event(f"Traceback: {SENSITIVE}") is None
    assert diagnostic_event(log_line(timestamp, "runtime.turn", "INFO", SENSITIVE)) is None


def test_collection_keeps_snapshot_when_docker_fails(tmp_path, monkeypatch):
    snapshot = tmp_path / "events.json"
    snapshot.write_text('{"previous": true}')

    def docker_failure(args, **kwargs):
        assert args[-3:] == ["--tail", str(MAX_LOG_LINES), "liveprod_core"]
        assert kwargs["stderr"] == subprocess.STDOUT
        raise subprocess.CalledProcessError(1, args, output=SENSITIVE)

    monkeypatch.setattr(subprocess, "run", docker_failure)
    try:
        collect(snapshot)
    except subprocess.CalledProcessError:
        pass
    else:
        raise AssertionError("Docker failure should reach the collector entry point")
    assert snapshot.read_text() == '{"previous": true}'


def test_mcp_auth_tool_listing_and_redacted_result(tmp_path):
    snapshot = tmp_path / "events.json"
    now = datetime.now(UTC).replace(microsecond=0)
    ts = (now - timedelta(minutes=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    event = diagnostic_event(log_line(ts, "runtime.approval_flow", "INFO",
                             f"Pipeline: paused for approval {APPROVAL} (['send_message']) {SENSITIVE}"))
    snapshot.write_text(json.dumps({
        "collected_at": now.isoformat(),
        "possibly_truncated": False,
        "events": [event],
    }))
    app = create_app(snapshot, hashlib.sha256(TOKEN.encode()).hexdigest(), host="testserver")

    async def run():
        async def startup():
            return {"type": "lifespan.startup"}

        lifecycle = asyncio.Queue()
        await lifecycle.put(await startup())
        replies = asyncio.Queue()
        task = asyncio.create_task(app({"type": "lifespan"}, lifecycle.get, replies.put))
        assert (await asyncio.wait_for(replies.get(), 2))["type"] == "lifespan.startup.complete"
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                headers={"accept": "application/json, text/event-stream"},
            ) as client:
                def rpc(method, params=None):
                    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}

                assert (await client.post("/mcp", json=rpc("tools/list"))).status_code == 401
                client.headers["authorization"] = f"Bearer {TOKEN}"
                unauthorized_origin = await client.post(
                    "/mcp", headers={"origin": "https://untrusted.example"}, json=rpc("tools/list")
                )
                assert unauthorized_origin.is_error
                initialize = await client.post("/mcp", json=rpc("initialize", {
                    "protocolVersion": "2025-06-18", "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                }))
                assert initialize.status_code == 200
                listing = await client.post("/mcp", json=rpc("tools/list"))
                assert [tool["name"] for tool in listing.json()["result"]["tools"]] == [
                    "query_liveprod_events"
                ]
                async def query(**args):
                    return await client.post("/mcp", json=rpc("tools/call", {
                        "name": "query_liveprod_events", "arguments": args,
                    }))

                result = await query(approval_id=APPROVAL)
                assert SENSITIVE not in result.text
                assert result.json()["result"]["structuredContent"]["events"] == [event]
                assert (await query(lookback_minutes=1)).json()["result"]["structuredContent"]["events"] == []
                assert (await query(approval_id="not-an-id")).json()["result"]["isError"] is True
                assert (await query(lookback_minutes=121)).json()["result"]["isError"] is True
                snapshot.unlink()
                assert (await query()).json()["result"]["structuredContent"]["status"] == "snapshot_unavailable"
        finally:
            await lifecycle.put({"type": "lifespan.shutdown"})
            await asyncio.wait_for(task, 2)

    asyncio.run(run())
