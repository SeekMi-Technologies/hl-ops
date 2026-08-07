"""Fail-closed request validation for the memory-scope operator script."""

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
