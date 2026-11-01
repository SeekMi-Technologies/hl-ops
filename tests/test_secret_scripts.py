"""Behavioral contracts for Docker-secret rotation and the container env shim."""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def test_org_secrets_cover_blank_create_rotate_and_in_use_keep(tmp_path):
    calls = tmp_path / "docker-calls"
    _executable(
        tmp_path / "sops",
        """#!/usr/bin/env bash
set -eu
printf '%s' "$SOPS_PAYLOAD"
""",
    )
    _executable(
        tmp_path / "docker",
        """#!/usr/bin/env bash
set -eu
name="${3:-}"
case "$1 $2 $name" in
  "secret inspect mark12_jwt_secret") exit 1 ;;
  "secret inspect mark12_pg_password"|"secret inspect mark12_admin_password") exit 0 ;;
  "secret rm mark12_pg_password") exit 0 ;;
  "secret rm mark12_admin_password") exit 1 ;;
  "secret create mark12_jwt_secret"|"secret create mark12_pg_password")
    value="$(cat)"
    printf 'create %s=%s\n' "$name" "$value" >> "$DOCKER_CALLS"
    ;;
  *) printf 'unexpected %s\n' "$*" >&2; exit 90 ;;
esac
""",
    )
    env = {
        **os.environ,
        "DOCKER_CALLS": str(calls),
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "SOPS_PAYLOAD": (
            "realtime_api_key=\n"
            "jwt_secret=new-jwt\n"
            "pg_password=new-pg\n"
            "admin_password=new-admin\n"
        ),
    }

    result = subprocess.run(
        ["bash", "bin/secrets.sh", "org", "mark12"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert "skip mark12_realtime_api_key (empty" in result.stdout
    assert "secret mark12_jwt_secret" in result.stdout
    assert "rotated mark12_pg_password" in result.stdout
    assert "kept mark12_admin_password (in use" in result.stdout
    recorded = calls.read_text("utf-8")
    assert "create mark12_jwt_secret=new-jwt" in recorded
    assert "create mark12_pg_password=new-pg" in recorded
    assert "realtime" not in recorded
    assert "new-admin" not in recorded


@pytest.mark.parametrize("value", [
    "whsec_c3ludGhldGljLWtleQ=",
    "whsec_c3ludGhldGljLWtleQ==",
    "embedded=equals=value=",
    r"literal\backslash=",
    "surrounding spaces = ",
])
@pytest.mark.parametrize("newline", ["\n", ""])
def test_materialized_secret_preserves_exact_dotenv_value(tmp_path, value, newline):
    output = tmp_path / "secret-bytes"
    _executable(tmp_path / "sops", '#!/bin/bash\nprintf "%s" "$SOPS_PAYLOAD"\n')
    _executable(tmp_path / "docker", '''#!/bin/bash
set -eu
case "$1 $2" in
  "secret inspect") exit 1 ;;
  "secret create")
    [[ "$3" == acme_phone_sip_webhook_secret ]]
    cat > "$SECRET_OUTPUT" ;;
  *) exit 90 ;;
esac
''')
    result = subprocess.run(
        ["bash", "bin/secrets.sh", "org", "acme"], cwd=ROOT,
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}",
             "SOPS_PAYLOAD": "phone_sip_webhook_secret=" + value + newline,
             "SECRET_OUTPUT": str(output)},
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert output.read_bytes() == value.encode()
    assert value not in result.stdout + result.stderr


@pytest.mark.parametrize('name,variable', [
    ('realtime_api_key', 'HL_REALTIME_API_KEY'),
    ('participation_api_key', 'HL_PARTICIPATION_API_KEY'),
    ('blob_access_key', 'HL_BLOB_ACCESS_KEY'),
    ('blob_secret_key', 'HL_BLOB_SECRET_KEY'),
    ('smtp_username', 'HL_SMTP_USERNAME'),
    ('smtp_password', 'HL_SMTP_PASSWORD'),
    ('google_api_key', 'HL_GOOGLE_API_KEY'),
    ('google_client_id', 'HL_GOOGLE_CLIENT_ID'),
    ('google_client_secret', 'HL_GOOGLE_CLIENT_SECRET'),
])
def test_entrypoint_exports_optional_key_without_printing_it(tmp_path, name, variable):
    secret_dir = tmp_path / "secrets"
    secret_dir.mkdir()
    (secret_dir / name).write_text("server-secret", encoding="utf-8")
    source = (ROOT / "bin" / "hl-entry.sh").read_text("utf-8")
    source = source.replace(
        'file="/run/secrets/${pair%%:*}"',
        f'file="{secret_dir}/${{pair%%:*}}"',
    )
    entrypoint = tmp_path / "hl-entry.sh"
    _executable(entrypoint, source)

    result = subprocess.run(
        [
            str(entrypoint),
            "sh",
            "-c",
            f'test "${variable}" = "server-secret"',
        ],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert result.stderr == ""
