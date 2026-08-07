"""Fail-closed request validation for the memory-scope operator script."""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["ACME;bad", "dry-run"], "invalid org"),
        (["acme", "delete"], "mode must be audit, dry-run, apply, or rollback"),
        (["acme", "apply"], "apply requires confirmation: APPLY acme"),
        (["acme", "rollback", "WRONG"], "rollback requires confirmation: ROLLBACK acme"),
        (["acme", "dry-run", "", "not-a-run"], "run-id must be numeric"),
    ],
)
def test_invalid_request_fails_before_docker(args: list[str], message: str):
    result = subprocess.run(
        ["bash", "bin/memory-scope.sh", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 2
    assert message in result.stderr
    assert "docker:" not in result.stderr


def test_success_waits_for_stack_service_and_config_cleanup(tmp_path):
    calls = tmp_path / "docker-calls"
    docker = tmp_path / "docker"
    docker.write_text(
        """#!/usr/bin/env bash
set -eu
printf '%s\\n' "$*" >> "$DOCKER_CALLS"
case "$1 $2" in
  "service inspect") echo "ghcr.io/example/app:main-test@sha256:digest" ;;
  "secret ls") ;;
  "run --rm") echo '{"services": {}}' ;;
  "stack deploy") cat >/dev/null ;;
  "service ps") echo "Complete 1 second ago" ;;
  "service logs") echo "read_only=true" ;;
  "stack rm"|"service ls"|"config ls") ;;
  *) echo "unexpected docker call: $*" >&2; exit 90 ;;
esac
""",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    env = {
        **os.environ,
        "DOCKER_CALLS": str(calls),
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
    }

    result = subprocess.run(
        ["bash", "bin/memory-scope.sh", "acme", "audit", "", "12345"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert "read_only=true" in result.stdout
    assert "memory-scope: completed" in result.stdout
    assert "memory-scope: cleanup confirmed" in result.stdout
    recorded = calls.read_text("utf-8")
    assert "stack rm hl-maintenance-acme-memory-12345" in recorded
    assert "service ls --filter label=com.docker.stack.namespace=" in recorded
    assert "config ls --filter label=com.docker.stack.namespace=" in recorded
