"""Fail-closed contract for the one-off MARK12 -> LARRY1 provider-key bootstrap."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".github/scripts/sync-larry1-realtime-secret.py"
WORKFLOW = ROOT / ".github/workflows/larry1-realtime-secret.yml"


def test_remote_sync_script_parses_as_manager_python_36():
    ast.parse(SCRIPT.read_text(), filename=str(SCRIPT), feature_version=(3, 6))


def _write_fake_sops(path: Path) -> None:
    path.write_text(
        textwrap.dedent(
            r"""
            #!/usr/bin/env python3
            import pathlib, sys
            args = sys.argv[1:]
            if "--decrypt" in args:
                sys.stdout.buffer.write(pathlib.Path(args[-1]).read_bytes())
            elif "--encrypt" in args:
                raw = sys.stdin.buffer.read()
                sys.stdout.buffer.write(b"ENC\n" + raw.replace(b"sk-test-provider", b"[encrypted]"))
            else:
                raise SystemExit(3)
            """
        ).lstrip()
    )
    path.chmod(0o700)


def _run(tmp_path: Path, *, target_key: str = "") -> subprocess.CompletedProcess[str]:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    _write_fake_sops(fake_bin / "sops")
    source = tmp_path / "mark12.enc"
    target = tmp_path / "larry1.enc"
    output = tmp_path / "out.enc"
    payload = tmp_path / "payload.json"
    source.write_text(
        "jwt_secret=source-jwt\npg_password=source-pg\nadmin_email=old@example.com\n"
        "admin_password=source-admin\nrealtime_api_key=sk-test-provider-123456789\n"
    )
    target.write_text(
        "jwt_secret=target-jwt\npg_password=target-pg\nadmin_email=zyin29@jh.edu\n"
        f"admin_password=target-admin\nrealtime_api_key={target_key}\n"
        "twilio_auth_token=target-twilio\n"
    )
    payload.write_text(
        json.dumps(
            {
                "source_org": "mark12",
                "target_org": "larry1",
                "sops_age_key": "AGE-SECRET-KEY-test",
            }
        )
    )
    env = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(payload), str(source), str(target), str(output)],
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )


def test_sync_preserves_unique_larry1_secrets_and_writes_ciphertext_only(tmp_path: Path):
    result = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    ciphertext = (tmp_path / "out.enc").read_text()
    assert "target-jwt" in ciphertext
    assert "target-pg" in ciphertext
    assert "target-twilio" in ciphertext
    assert "source-jwt" not in ciphertext
    assert "source-pg" not in ciphertext
    assert "sk-test-provider" not in ciphertext
    assert "[encrypted]-123456789" in ciphertext


def test_sync_refuses_to_replace_a_different_larry1_provider_key(tmp_path: Path):
    result = _run(tmp_path, target_key="sk-other-provider-123456789")
    assert result.returncode == 2
    assert "refusing overwrite" in result.stderr
    assert not (tmp_path / "out.enc").exists()


def test_workflow_is_manual_larry1_only_and_commits_only_ciphertext():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    assert set(workflow["on"]) == {"workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "write"}
    steps = workflow["jobs"]["sync"]["steps"]
    combined = "\n".join(str(step.get("run", "")) for step in steps)
    assert "reuse-mark12-realtime-key-for-larry1" in combined
    assert "sync-larry1-realtime-secret.py" in combined
    assert "orgs/larry1/secrets.enc.next" in combined
    assert "git add -- orgs/larry1/secrets.enc" in combined
    assert "git push origin HEAD:main" in combined
    assert "realtime_api_key=sk-" not in combined
    assert "SOPS_AGE_KEY='$SOPS_AGE_KEY'" not in combined
