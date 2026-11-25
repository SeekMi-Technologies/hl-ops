"""Convert local Swarm logs into a bounded snapshot of diagnostic events."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

SERVICE = "liveprod_core"
SNAPSHOT = Path("/var/lib/devin-liveprod-logs/events.json")
HISTORY_MINUTES = 120
MAX_LOG_LINES = 1200
APPROVAL_ID = r"[a-f0-9]{32}"
LOG_LINE = re.compile(
    r"^(?P<timestamp>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d{1,9})?Z "
    r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3} \| "
    r"(?P<level>DEBUG|INFO|SUCCESS|WARNING|ERROR|CRITICAL)\s* \| "
    r"hidden_layer\.(?P<module>[\w.]+):\w+:\d+ - (?P<message>.*)$"
)
APPROVAL_EVENTS = (
    ("approval_requested", re.compile(
        rf"Pipeline: paused for approval (?P<id>{APPROVAL_ID}) \((?P<tools>\[[^\]]{{0,512}}\])"
    )),
    ("approval_dismissed", re.compile(rf"Pipeline: approval (?P<id>{APPROVAL_ID}) dismissed by ")),
    ("approval_resume_failed", re.compile(r"Pipeline: approval resume failed: ")),
)


def diagnostic_event(line: str) -> dict[str, str] | None:
    match = LOG_LINE.match(line)
    if match is None:
        return None
    timestamp, level, module, message = match.groups()
    event = {"timestamp": timestamp + "Z", "level": level}

    if module == "runtime.approval_flow":
        for kind, pattern in APPROVAL_EVENTS:
            approval = pattern.match(message)
            if approval:
                event["event"] = kind
                fields = approval.groupdict()
                if approval_id := fields.get("id"):
                    event["approval_id"] = approval_id
                if "'send_message'" in fields.get("tools", ""):
                    event["tool"] = "send_message"
                return event
        event["event"] = "approval"
    elif module.startswith(("channels.feishu", "tools.feishu_cli")):
        event["event"] = "feishu"
    elif module == "channels.voice.live_bridge" and re.match(
        r"Live (?:background reply|follow-up) to Feishu failed:", message
    ):
        event["event"] = "feishu"
    elif level in {"WARNING", "ERROR", "CRITICAL"}:
        event["event"] = "application_warning_or_error"
    else:
        return None

    return event


def collect(snapshot: Path = SNAPSHOT) -> None:
    through = datetime.now(UTC).replace(microsecond=0)
    since = through - timedelta(minutes=HISTORY_MINUTES)
    logs = subprocess.run(
        ["/usr/bin/docker", "service", "logs", "--raw", "--timestamps",
         "--since", since.isoformat(), "--tail", str(MAX_LOG_LINES), SERVICE],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        check=True,
    )
    lines = logs.stdout.splitlines()
    events = [event for line in lines if (event := diagnostic_event(line))]
    data = {
        "collected_at": through.isoformat(),
        "window_start": since.isoformat(),
        "possibly_truncated": len(lines) >= MAX_LOG_LINES,
        "events": events,
    }
    # Publish atomically so an MCP query always sees a complete snapshot.
    with tempfile.NamedTemporaryFile(mode="w", dir=snapshot.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(data, handle, separators=(",", ":"))
            handle.flush()
            temporary.chmod(0o644)
            temporary.replace(snapshot)
        finally:
            temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        collect()
    except (OSError, subprocess.SubprocessError) as exc:
        # The subprocess error may include unfiltered output. Log only the failure type.
        sys.exit(f"Liveprod diagnostics collection failed: {type(exc).__name__}")
