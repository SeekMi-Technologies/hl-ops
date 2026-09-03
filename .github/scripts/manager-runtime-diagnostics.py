"""Read-only, privacy-filtered MARK12 diagnostics, executed on the manager.

Only the fixed services below are inspected. Never dump service environments,
request bodies, transcripts, SQL parameters or raw logs into Actions. Both Docker
log streams are captured: successful `docker service logs` also writes stderr.
Unrecognized log lines are counted, not published. No third-party dependencies.
"""

import json
import math
import re
import subprocess
from datetime import datetime, timezone


SERVICES = ("mark12_core", "traefik_traefik")
MAX_TASKS = 2
LOG_TAIL = 600
TIMEOUT = 25
STAMP = re.compile(r"^(\d{4}-\d\d-\d\dT\S+)\s+")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
FRAME = re.compile(r'File "([^"\n]+\.py)", line (\d+), in ([\w<>]+)')
EXCEPTION = re.compile(r"^([\w.]+(?:Error|Exception|Timeout|Exit|Interrupt))(?::|$)")
PROVIDER_CODES = frozenset((
    "unknown", "credit_balance_exhausted", "organization_spend_limit_exceeded",
    "project_spend_limit_exceeded", "organization_usage_limit_exceeded",
    "insufficient_quota", "rate_limit_exceeded", "slow_down",
))


def provider_metadata(body):
    """Project the approved provider audit envelope; never echo free-form fields."""
    match = re.search(r"Realtime session provider rejected request: ([3-5][0-9]{2}) diagnostics=(.*)$", body)
    if not match:
        return None
    try:
        data = json.loads(match[2])
    except (ValueError, RecursionError):
        data = {}
    data = data if isinstance(data, dict) else {}
    result = {"status": int(match[1])}
    for field, allowed in (
        ("category", ("quota", "rate_limit", "limited")),
        ("code", PROVIDER_CODES),
        ("error_type", ("unknown", "insufficient_quota", "rate_limit_error")),
    ):
        value = data.get(field)
        result[field] = value if isinstance(value, str) and value in allowed else "unknown"
    request_id = data.get("request_id")
    result["request_id"] = (request_id if isinstance(request_id, str)
                            and re.fullmatch(r"req_[a-fA-F0-9]{32}", request_id) else "unavailable")
    # Retry-After is optional; retain numeric delay only in the operator report.
    delay = data.get("retry_after")
    result["retry_after_seconds"] = (int(delay) if isinstance(delay, str)
                                      and re.fullmatch(r"[0-9]{1,9}", delay) else None)
    return result


def scrub(text):
    """Defense in depth for the small operational fields we explicitly emit."""
    text = ANSI.sub("", str(text))
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text)
    text = re.sub(r"https?://[^\s\"'<>]+", "[URL]", text)
    text = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[EMAIL]", text)
    text = re.sub(r"\b(?:sk|pk|hl)-[\w-]+", "[KEY]", text)
    text = re.sub(r"\beyJ[\w.-]+", "[TOKEN]", text)
    text = re.sub(r"(?i)\bBearer\s+\S+", "Bearer [TOKEN]", text)
    text = re.sub(
        r"(?i)\b(password|token|secret|api[_-]?key|access[_-]?key|authorization|cookie)"
        r"\s*[:=]\s*\S+", r"\1=[REDACTED]", text,
    )
    return text[:500]


def health_metadata(body):
    """Only fixed outcomes and finite, bounded numeric health timings may escape."""
    match = re.search(r"Realtime (health probe|event loop) diagnostics=(.*)$", body)
    if not match or len(match[2]) > 2048:
        return None
    try:
        data = json.loads(match[2])
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None

    def milliseconds(value):
        # A day is a diagnostic bound, not a connection or session deadline.
        return (type(value) in (int, float) and 0 <= value <= 86400000
                and math.isfinite(value))

    if match[1] == "event loop":
        lag = data.get("lag_ms")
        return {"kind": "realtime_loop_lag", "lag_ms": lag} if milliseconds(lag) else None
    status = data.get("status")
    outcome = data.get("outcome")
    durations = data.get("timing_ms")
    if (type(status) is not int or not 100 <= status <= 599
            or outcome not in ("response", "error", "http_error", "validation_error", "cancelled")
            or not isinstance(durations, dict)):
        return None
    timings = {
        name: durations[name]
        for name in ("pre_handler", "executor_queue", "lookup", "resume", "total")
        if name in durations and milliseconds(durations[name])
    }
    return {"kind": "realtime_health", "status": status, "outcome": outcome,
            "timing_ms": timings}


def diagnostic_line(line, service):
    """Extract structural evidence; default-deny arbitrary application content."""
    line = ANSI.sub("", line)
    match = STAMP.match(line)
    timestamp = match.group(1) if match else ""
    body = line[match.end():] if match else line
    frame = FRAME.search(body)
    if frame:
        # Keep code locations, not local variable values or source statements.
        return {"time": timestamp, "kind": "frame", "file": scrub(frame[1]),
                "line": int(frame[2]), "function": frame[3]}
    body = body.strip()
    exception = EXCEPTION.match(body)
    if exception:
        result = {"time": timestamp, "kind": "exception", "type": exception[1]}
        # Schema identifiers are safe and essential for missing-migration diagnosis.
        schema = re.search(r'(relation|column|table) "([A-Za-z_][\w.]*)" does not exist', body)
        if schema:
            result["schema_error"] = schema.group(0)
        return result
    if "Traceback (most recent call last)" in body or body == "Exception in ASGI application":
        return {"time": timestamp, "kind": "traceback"}
    # The voice route and sideband log only static text, exception class and status.
    # Reject any richer payload rather than relying on token/PII regexes alone.
    provider = provider_metadata(body) if service == "mark12_core" else None
    if provider:
        return {"time": timestamp, "kind": "realtime_provider", **provider}
    health = health_metadata(body) if service == "mark12_core" else None
    if health:
        return {"time": timestamp, **health}
    realtime = re.search(
        r"\bRealtime (?:session transport failed|session provider rejected request|"
        r"sideband attachment failed|sideband stopped unexpectedly|"
        r"sideband heartbeat failed|provider hangup failed|provider hangup rejected)"
        r": [A-Za-z0-9_. -]{1,80}$", body,
    )
    if realtime:
        return {"time": timestamp, "kind": "realtime", "message": realtime.group(0)}
    # A generic error/warning's location and severity are useful without its body.
    loguru = re.search(r"\|\s*(ERROR|WARNING|CRITICAL)\s*\|\s*([\w.:]+)\s*-", body)
    if loguru:
        return {"time": timestamp, "kind": "application_error", "level": loguru[1],
                "location": loguru[2], "message": "[CONTENT OMITTED]"}
    if service == "traefik_traefik":
        # Do not export other orgs' ingress log messages or request URLs.
        level = re.search(r'\b(?:level=|"level":\s*")(error|warn|fatal)\b|\b(ERR|WRN|FTL)\b', body)
        if level:
            categories = [name for name, pattern in (
                ("timeout", r"timeout|timed out|deadline exceeded"),
                ("connection_refused", r"connection refused"),
                ("connection_reset", r"connection reset|broken pipe"),
                ("unexpected_eof", r"\bEOF\b|incomplete response"),
                ("tls", r"TLS|certificate|handshake"),
                ("docker_provider", r"providerName=docker|providerName=swarm|Docker API"),
            ) if re.search(pattern, body, re.I)]
            return {"time": timestamp, "kind": "ingress_error", "categories": categories,
                    "mark12_mentioned": "mark12" in body.lower()}
    return None


def run_docker(args):
    try:
        # The manager's system Python is 3.6: capture_output/text arrived in 3.7.
        result = subprocess.run(["docker", *args], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, universal_newlines=True,
                                errors="replace", timeout=TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        # Never emit timeout partial buffers (they can contain raw log payloads).
        return None, "timeout"
    except OSError as exc:
        return None, type(exc).__name__
    if result.returncode:
        return None, "docker_exit_" + str(result.returncode)
    return result, None


def collect_service(service):
    if service not in SERVICES:
        raise ValueError("service is not in the fixed diagnostic scope")
    report = {"service": service, "tasks": [], "errors": []}
    result, error = run_docker(["service", "ps", "--no-trunc", "--format", "{{json .}}", service])
    if error:
        report["errors"].append("task_list:" + error)
        return report
    try:
        rows = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        if not all(isinstance(row, dict) for row in rows):
            raise ValueError("invalid task row")
    except (ValueError, TypeError):
        report["errors"].append("task_list:invalid_json")
        return report
    report["total_tasks"] = len(rows)
    # Prefer active tasks, then the most recent previous task in Docker's output.
    rows.sort(key=lambda row: row.get("DesiredState") != "Running")
    for row in rows[:MAX_TASKS]:
        task_id = row.get("ID", "")
        if not isinstance(task_id, str) or not re.fullmatch(r"[a-z0-9]{25}", task_id):
            report["errors"].append("task_list:invalid_task_id")
            continue
        task = {"id": task_id, "node": scrub(row.get("Node", "")),
                "state": scrub(row.get("CurrentState", "")),
                "desired": scrub(row.get("DesiredState", "")),
                "task_error_present": bool(row.get("Error")), "events": []}
        result, error = run_docker(["service", "logs", "--timestamps", "--raw", "--since", "2h",
                                   "--tail", str(LOG_TAIL), task_id])
        if error:
            report["errors"].append("task_logs:" + task_id + ":" + error)
        else:
            for stream in ("stdout", "stderr"):
                lines = getattr(result, stream).splitlines()
                task[stream + "_lines"] = len(lines)
                omitted = 0
                for line in lines:
                    event = diagnostic_line(line, service)
                    if event:
                        task["events"].append({"stream": stream, **event})
                    else:
                        omitted += 1
                task[stream + "_omitted"] = omitted
        report["tasks"].append(task)
    if not rows:
        report["errors"].append("task_list:empty")
    return report


def main():
    report = {"captured_at": datetime.now(timezone.utc).isoformat(),
              "window": "2h", "tail_per_task": LOG_TAIL, "raw_logs_exported": False,
              "services": [collect_service(service) for service in SERVICES]}
    print(json.dumps(report, ensure_ascii=True, indent=2))
    return int(any(service["errors"] for service in report["services"]))


if __name__ == "__main__":
    raise SystemExit(main())
