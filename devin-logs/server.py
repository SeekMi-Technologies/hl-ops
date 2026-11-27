"""Serve one read-only MCP tool from a snapshot that contains no raw messages."""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import secrets
from datetime import UTC, datetime, timedelta
from itertools import groupby
from pathlib import Path
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from starlette.datastructures import Headers
from starlette.responses import Response
from typing_extensions import NotRequired, TypedDict

from collector import APPROVAL_ID, SERVICE, SNAPSHOT

AUDIT = logging.getLogger("devin_logs.audit")
TOKEN_DIGEST_PATH = Path("/run/secrets/liveprod_logs_token_sha256")
HOST = "liveprod-logs.stevin.app"
TIME_BOUND = re.compile(
    r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)$"
)


class DiagnosticEvent(TypedDict):
    timestamp: str
    level: str
    event: str
    approval_id: NotRequired[str]
    tool: NotRequired[str]


class QueryResult(BaseModel):
    status: str
    service: str
    window_start: str | None = None
    window_end: str | None = None
    collected_at: str | None = None
    available_from: str | None = None
    available_through: str | None = None
    source_incomplete: bool = False
    possibly_truncated: bool = False
    next_cursor: str | None = None
    events: list[DiagnosticEvent] = Field(default_factory=list)


class PageCursor(BaseModel):
    window_start: str | None
    window_end: str
    approval_id: Annotated[str | None, Field(pattern=f"^{APPROVAL_ID}$")]
    before: tuple[str, str, str, str, str, int]


def time_bound(value: str) -> str:
    match = TIME_BOUND.fullmatch(value)
    if match is None:
        raise ValueError("Use an ISO 8601 timestamp with a UTC offset, such as 2026-11-25T18:00:00-05:00")
    seconds, fraction, offset = match.groups()
    utc_seconds = datetime.fromisoformat(seconds + offset).astimezone(UTC)
    return f"{utc_seconds.isoformat(timespec='seconds')[:-6]}.{(fraction or '').ljust(9, '0')}Z"


def event_key(event: DiagnosticEvent) -> tuple[str, str, str, str, str]:
    return (
        event["timestamp"], event["level"], event["event"],
        event.get("approval_id", ""), event.get("tool", ""),
    )


def create_app(snapshot: Path, token_digest: str, host: str = HOST):
    if not re.fullmatch(r"[a-f0-9]{64}", token_digest):
        raise ValueError("A dedicated bearer token SHA-256 digest is required")
    expected_digest = bytes.fromhex(token_digest)
    server = FastMCP(
        "Liveprod diagnostics",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[host],
            allowed_origins=[],
        ),
    )

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    def query_liveprod_events(
        lookback_minutes: Annotated[int | None, Field(ge=1)] = None,
        approval_id: Annotated[str | None, Field(pattern=f"^{APPROVAL_ID}$")] = None,
        limit: Annotated[int, Field(ge=1, le=100)] = 50,
        start_time: Annotated[str | None, Field(max_length=35)] = None,
        end_time: Annotated[str | None, Field(max_length=35)] = None,
        all_retained: bool = False,
        cursor: Annotated[str | None, Field(max_length=1024)] = None,
    ) -> QueryResult:
        """Read redacted liveprod Core events newest first. Pass all_retained=true
        for the full available history, or start_time and optional end_time for
        an ISO 8601 range (start inclusive, end exclusive, timezone required).
        The default lookback is 15 minutes. Filter by approval_id if needed.
        To continue, pass next_cursor as cursor with only an optional limit.

        Events cover approval, Feishu and application warnings/errors. Coverage
        reports the oldest and newest timestamps Docker currently exposes.
        """
        try:
            data = json.loads(snapshot.read_text())
            collected_at = datetime.fromisoformat(data["collected_at"])
        except (OSError, ValueError, KeyError):
            return QueryResult(service=SERVICE, status="snapshot_unavailable")
        if datetime.now(UTC) - collected_at > timedelta(seconds=150):
            return QueryResult(service=SERVICE, status="snapshot_stale")

        before = None
        if cursor is not None:
            other_filters = (start_time, end_time, lookback_minutes, approval_id)
            if all_retained or any(value is not None for value in other_filters):
                raise ValueError("Pass cursor with only an optional limit")
            try:
                page = PageCursor.model_validate_json(base64.b64decode(cursor, altchars=b"-_", validate=True))
            except ValueError:
                raise ValueError("Invalid cursor. Use next_cursor from the previous page") from None
            start, end, approval_id, before = page.window_start, page.window_end, page.approval_id, page.before
        else:
            if sum((all_retained, start_time is not None, lookback_minutes is not None)) > 1:
                raise ValueError("Choose all_retained, start_time or lookback_minutes")
            end = time_bound(end_time or data["collected_at"])
            if all_retained:
                start = None
            elif start_time is not None:
                start = time_bound(start_time)
            else:
                try:
                    whole_seconds = datetime.fromisoformat(end[:19] + "Z")
                    lookback_start = whole_seconds - timedelta(minutes=lookback_minutes or 15)
                    start = lookback_start.isoformat(timespec="seconds")[:-6] + end[19:]
                except OverflowError:
                    raise ValueError("The lookback is out of range. Use all_retained for all history") from None
            if start is not None and start >= end:
                raise ValueError("start_time must precede end_time")

        matches = [
            event for event in data["events"]
            if (start is None or event["timestamp"] >= start)
            and event["timestamp"] < end
            and (approval_id is None or event.get("approval_id") == approval_id)
        ]
        matches.sort(key=event_key, reverse=True)
        events = []
        next_cursor = None
        last = None
        for key, duplicates in groupby(matches, key=event_key):
            for occurrence, event in enumerate(duplicates):
                position = (*key, -occurrence)
                if before is not None and position >= before:
                    continue
                if len(events) == limit:
                    page = PageCursor(window_start=start, window_end=end, approval_id=approval_id, before=last)
                    next_cursor = base64.urlsafe_b64encode(page.model_dump_json().encode()).decode()
                    break
                events.append(event)
                last = position
            if next_cursor:
                break

        incomplete = data["source_incomplete"]
        AUDIT.warning("Liveprod diagnostics read continued=%s filtered=%s count=%d more=%s",
                      cursor is not None, approval_id is not None, len(events), next_cursor is not None)
        return QueryResult(
            status="ok",
            service=SERVICE,
            window_start=start,
            window_end=end,
            collected_at=data["collected_at"],
            available_from=data["available_from"],
            available_through=data["available_through"],
            source_incomplete=incomplete,
            possibly_truncated=incomplete or next_cursor is not None,
            next_cursor=next_cursor,
            events=events,
        )

    mcp_app = server.streamable_http_app()

    async def authenticated_app(scope, receive, send):
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            provided = headers.getlist("authorization")
            token = provided[0].removeprefix("Bearer ") if len(provided) == 1 else ""
            has_bearer = len(provided) == 1 and provided[0].startswith("Bearer ")
            if not has_bearer or not secrets.compare_digest(
                hashlib.sha256(token.encode()).digest(), expected_digest
            ):
                response = Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
                await response(scope, receive, send)
                return
        await mcp_app(scope, receive, send)

    return authenticated_app


def app_factory():
    return create_app(SNAPSHOT, TOKEN_DIGEST_PATH.read_text().strip())
