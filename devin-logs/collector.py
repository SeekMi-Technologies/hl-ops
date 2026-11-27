"""Project the retained Swarm logs onto a snapshot of diagnostic events."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

SERVICE = "liveprod_core"
SNAPSHOT = Path("/var/lib/devin-liveprod-logs/retained-events.json")
APPROVAL_ID = r"[a-f0-9]{32}"
DOCKER_TIMESTAMP = r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?Z"
TIMESTAMP_PREFIX = re.compile(rf"^{DOCKER_TIMESTAMP} ")
LOG_LINE = re.compile(
    rf"^{DOCKER_TIMESTAMP} "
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
    timestamp, fraction, level, module, message = match.groups()
    event = {"timestamp": f"{timestamp}.{(fraction or '').ljust(9, '0')}Z", "level": level}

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
    command = ["/usr/bin/docker", "service", "logs", "--raw", "--timestamps", SERVICE]
    events = []
    available_from = available_through = None
    source_incomplete = False
    # systemd bounds the run time. Process stdout incrementally so raw history
    # is neither held in memory as one string nor copied to disk.
    with subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
    ) as logs:
        for line in logs.stdout:
            match = TIMESTAMP_PREFIX.match(line)
            if match is None:
                if line.lower().startswith("warning: incomplete log stream"):
                    source_incomplete = True
                continue
            timestamp, fraction = match.groups()
            stamp = f"{timestamp}.{(fraction or '').ljust(9, '0')}Z"
            available_from = stamp if available_from is None else min(stamp, available_from)
            available_through = stamp if available_through is None else max(stamp, available_through)
            if event := diagnostic_event(line.rstrip("\n")):
                events.append(event)
        if returncode := logs.wait():
            raise subprocess.CalledProcessError(returncode, command)
    data = {
        "collected_at": datetime.now(UTC).isoformat(),
        "available_from": available_from,
        "available_through": available_through,
        "source_incomplete": source_incomplete,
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
