"""Serve one read-only MCP tool from a snapshot that contains no raw messages."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from starlette.datastructures import Headers
from starlette.responses import Response
from typing_extensions import NotRequired, TypedDict

from collector import APPROVAL_ID, HISTORY_MINUTES, SERVICE, SNAPSHOT

AUDIT = logging.getLogger("devin_logs.audit")
TOKEN_DIGEST_PATH = Path("/run/secrets/liveprod_logs_token_sha256")
HOST = "liveprod-logs.stevin.app"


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
    collected_at: str | None = None
    possibly_truncated: bool = False
    events: list[DiagnosticEvent] = Field(default_factory=list)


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
        lookback_minutes: Annotated[int, Field(ge=1, le=HISTORY_MINUTES)] = 15,
        approval_id: Annotated[str | None, Field(pattern=f"^{APPROVAL_ID}$")] = None,
        limit: Annotated[int, Field(ge=1, le=100)] = 50,
    ) -> QueryResult:
        """Read redacted liveprod Core diagnostic events by time or approval ID.

        Events cover approval, Feishu and application warnings/errors. A successful
        query reports its coverage. It cannot establish whether a message was delivered.
        """
        try:
            data = json.loads(snapshot.read_text())
            collected_at = datetime.fromisoformat(data["collected_at"])
        except (OSError, ValueError, KeyError):
            return QueryResult(service=SERVICE, status="snapshot_unavailable")
        if datetime.now(UTC) - collected_at > timedelta(seconds=150):
            return QueryResult(service=SERVICE, status="snapshot_stale")

        start = (collected_at - timedelta(minutes=lookback_minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
        matches = [
            event for event in data["events"]
            if event["timestamp"] >= start
            and (approval_id is None or event.get("approval_id") == approval_id)
        ]
        matches.sort(key=lambda event: event["timestamp"], reverse=True)
        AUDIT.warning("Liveprod diagnostics read lookback_minutes=%d filtered=%s count=%d",
                      lookback_minutes, approval_id is not None, min(limit, len(matches)))
        return QueryResult(
            status="ok",
            service=SERVICE,
            window_start=start,
            collected_at=data["collected_at"],
            possibly_truncated=data["possibly_truncated"] or len(matches) > limit,
            events=matches[:limit],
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
