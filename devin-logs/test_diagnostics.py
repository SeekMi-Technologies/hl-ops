import hashlib
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta

import pytest
from starlette.testclient import TestClient

from collector import collect, diagnostic_event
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
        "timestamp": "2026-11-25T23:18:54.083595132Z", "level": "INFO",
        "event": "approval_requested", "approval_id": APPROVAL, "tool": "send_message",
    }
    assert diagnostic_event(feishu) == {
        "timestamp": "2026-11-25T23:18:54.083595132Z", "level": "ERROR", "event": "feishu",
    }
    assert diagnostic_event(f"Traceback: {SENSITIVE}") is None
    assert diagnostic_event(log_line(timestamp, "runtime.turn", "INFO", SENSITIVE)) is None


def test_collection_reads_retained_stream_and_keeps_previous_snapshot_on_failure(tmp_path, monkeypatch):
    snapshot = tmp_path / "events.json"
    popen = subprocess.Popen
    old = "1999-01-01T00:00:00.000000000Z"
    new = "2026-11-25T01:02:03.012345678Z"
    output = "\n".join([
        f"{old} unrelated health check",  # included in Docker retention coverage
        log_line(new, "channels.feishu", "ERROR", SENSITIVE),
        "warning: incomplete log stream. some logs could not be retrieved",
    ])
    returncode = 0

    def fake_docker(args, **kwargs):
        assert args == ["/usr/bin/docker", "service", "logs", "--raw", "--timestamps", "liveprod_core"]
        assert kwargs["stderr"] == subprocess.STDOUT
        return popen([sys.executable, "-c", f"print({output!r}); raise SystemExit({returncode})"], **kwargs)

    monkeypatch.setattr(subprocess, "Popen", fake_docker)
    collect(snapshot)
    saved = snapshot.read_text()
    data = json.loads(saved)
    assert data["available_from"] == old
    assert data["available_through"] == new
    assert data["source_incomplete"] is True
    assert len(data["events"]) == 1
    assert SENSITIVE not in saved

    returncode = 1
    with pytest.raises(subprocess.CalledProcessError):
        collect(snapshot)
    assert snapshot.read_text() == saved


def rpc(method, params=None):
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}


def query(client, **args):
    response = client.post("/mcp", json=rpc("tools/call", {
        "name": "query_liveprod_events", "arguments": args,
    }))
    assert SENSITIVE not in response.text
    return response.json()["result"]


def test_mcp_auth_tool_listing_and_redacted_result(tmp_path):
    snapshot = tmp_path / "events.json"
    now = datetime.now(UTC).replace(microsecond=0)
    ts = (now - timedelta(minutes=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    event = diagnostic_event(log_line(ts, "runtime.approval_flow", "INFO",
                             f"Pipeline: paused for approval {APPROVAL} (['send_message']) {SENSITIVE}"))
    snapshot.write_text(json.dumps({
        "collected_at": now.isoformat(),
        "available_from": event["timestamp"],
        "available_through": event["timestamp"],
        "source_incomplete": False,
        "events": [event],
    }))
    app = create_app(snapshot, hashlib.sha256(TOKEN.encode()).hexdigest(), host="testserver")

    with TestClient(app, headers={"accept": "application/json, text/event-stream"}) as client:
        assert client.post("/mcp", json=rpc("tools/list")).status_code == 401
        client.headers["authorization"] = f"Bearer {TOKEN}"
        unauthorized_origin = client.post(
            "/mcp", headers={"origin": "https://untrusted.example"}, json=rpc("tools/list")
        )
        assert unauthorized_origin.is_error
        initialize = client.post("/mcp", json=rpc("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        }))
        assert initialize.status_code == 200
        listing = client.post("/mcp", json=rpc("tools/list"))
        assert [tool["name"] for tool in listing.json()["result"]["tools"]] == ["query_liveprod_events"]

        assert query(client, approval_id=APPROVAL)["structuredContent"]["events"] == [event]
        assert query(client, lookback_minutes=1)["structuredContent"]["events"] == []
        assert query(client, approval_id="not-an-id")["isError"] is True
        snapshot.unlink()
        assert query(client)["structuredContent"]["status"] == "snapshot_unavailable"


def test_mcp_pages_entire_retention_and_preserves_the_window_on_refresh(tmp_path):
    snapshot = tmp_path / "events.json"
    now = datetime.now(UTC)
    old = "2026-11-23T23:18:54.123456789Z"
    new = "2026-11-24T02:05:06.000000000Z"
    oldest = diagnostic_event(log_line(old, "channels.feishu", "ERROR", SENSITIVE))
    latest = diagnostic_event(log_line(new, "runtime.approval_flow", "INFO", "approval updated"))
    data = {
        "collected_at": now.isoformat(), "available_from": old, "available_through": new,
        "source_incomplete": False, "events": [oldest, latest, latest],
    }
    snapshot.write_text(json.dumps(data))
    app = create_app(snapshot, hashlib.sha256(TOKEN.encode()).hexdigest(), host="testserver")

    with TestClient(app, headers={
        "accept": "application/json, text/event-stream", "authorization": f"Bearer {TOKEN}",
    }) as client:
        first = query(client, all_retained=True, limit=1)["structuredContent"]
        assert first["available_from"] == old
        assert first["events"] == [latest]
        assert first["next_cursor"]

        # New logs after the original upper bound stay out of this pagination.
        current = now + timedelta(seconds=1)
        added = current.strftime("%Y-%m-%dT%H:%M:%S.999999999Z")
        data["collected_at"] = (current + timedelta(seconds=1)).isoformat()
        data["events"].append({**oldest, "timestamp": added})
        snapshot.write_text(json.dumps(data))
        second = query(client, cursor=first["next_cursor"], limit=1)["structuredContent"]
        third = query(client, cursor=second["next_cursor"], limit=1)["structuredContent"]
        assert first["window_end"] == second["window_end"] == third["window_end"]
        assert second["events"] == [latest]
        assert third["events"] == [oldest]
        assert third["next_cursor"] is None

        bounded = query(
            client, start_time="2026-11-23T18:18:54.123456789-05:00", end_time=new,
        )["structuredContent"]
        assert bounded["events"] == [oldest]
        assert query(client, cursor="invalid")["isError"] is True
        assert query(client, cursor=first["next_cursor"], start_time=old)["isError"] is True
        assert query(client, start_time=new, end_time=old)["isError"] is True
