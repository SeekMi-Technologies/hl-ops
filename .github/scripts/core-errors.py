#!/usr/bin/env python3
"""Reduce one org core's raw container log (stdin) to its recent error blocks (stdout).

The raw log never leaves this process: only ERROR/CRITICAL records and tracebacks are kept,
identical blocks collapse to one with a count, and every kept line is redacted and truncated
before it is printed. loguru's variable dump under a traceback frame is dropped — it is where
message text and credentials would otherwise show up.
"""

from __future__ import annotations

import argparse
import re
import sys

MAX_LINE = 400
MAX_BLOCK_LINES = 80

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
_RECORD = re.compile(r"\|\s*(TRACE|DEBUG|INFO|SUCCESS|WARNING|ERROR|CRITICAL)\s*\|")
_TRACEBACK = "Traceback (most recent call last)"
# loguru `diagnose` annotates a frame's source line with the values of its variables.
_DIAGNOSE = re.compile(r"^\s*[│└╰|]*\s*[│└╰]")

_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 [redacted]"),
    (re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{8,}"), "[redacted-key]"),
    (re.compile(r"\bxox[a-z]-[A-Za-z0-9-]{8,}"), "[redacted-key]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "[redacted-key]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), "[redacted-jwt]"),
    (re.compile(r"(?i)((?:api[_-]?key|token|secret|password|passwd|authorization|cookie)"
                r"[\"']?\s*[:=]\s*[\"']?)[^\s\"',;&)]{4,}"), r"\1[redacted]"),
    (re.compile(r"(://[^/\s:@]+):[^@\s/]+@"), r"\1:[redacted]@"),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "[redacted-email]"),
)
_BLOB = re.compile(r"\b[A-Za-z0-9+/_-]{40,}={0,2}")
# A traceback frame names a source path, which is long and blob-shaped but not a secret.
_FRAME = re.compile(r'^\s*File "[^"]+", line \d+, in \S+$')


def redact(line: str) -> str:
    line = _ANSI.sub("", line).rstrip()
    for pattern, replacement in _REDACTIONS:
        line = pattern.sub(replacement, line)
    if not _FRAME.match(line):
        line = _BLOB.sub("[redacted-blob]", line)
    if len(line) > MAX_LINE:
        line = line[:MAX_LINE] + " …[truncated]"
    return line


def blocks(lines):
    """Yield each error block: an ERROR/CRITICAL record or a bare traceback, with the lines
    that follow it up to the next record of any other level."""
    current: list[str] | None = None
    for raw in lines:
        line = _ANSI.sub("", raw.rstrip("\n"))
        record = _RECORD.search(line)
        if record is not None:
            if current is not None:
                yield current
            current = [line] if record.group(1) in {"ERROR", "CRITICAL"} else None
            continue
        if current is None:
            if _TRACEBACK in line:
                current = [line]
            continue
        if _DIAGNOSE.match(line) or not line.strip():
            continue
        if len(current) < MAX_BLOCK_LINES:
            current.append(line)
        elif len(current) == MAX_BLOCK_LINES:
            current.append("…[block truncated]")
    if current is not None:
        yield current


def summarize(lines, limit: int) -> list[str]:
    """The `limit` most recent distinct error blocks, oldest first, each redacted."""
    seen: dict[str, dict] = {}
    for block in blocks(lines):
        clean = [redact(line) for line in block]
        key = "\n".join(_TIMESTAMP.sub("", line) for line in clean)
        entry = seen.pop(key, None) or {"count": 0}
        entry["count"] += 1
        entry["lines"] = clean
        seen[key] = entry  # re-inserted last: dict order is "most recently seen"
    out: list[str] = []
    recent = list(seen.values())[-limit:] if limit > 0 else []
    for entry in recent:
        out.append(f"=== seen {entry['count']}x; latest occurrence ===")
        out.extend(entry["lines"])
        out.append("")
    if not out:
        out.append("no ERROR records or tracebacks in the window")
    elif len(seen) > len(recent):
        out.insert(0, f"({len(seen) - len(recent)} older distinct error(s) not shown)")
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=5, help="distinct error blocks to print")
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 20:
        parser.error("--limit must be between 1 and 20")
    stream = open(sys.stdin.fileno(), encoding="utf-8", errors="replace", closefd=False)
    print("\n".join(summarize(stream, args.limit)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
