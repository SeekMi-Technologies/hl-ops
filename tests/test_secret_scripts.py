"""Behavioral contracts for Docker-secret rotation and the container env shim."""

import os
import shutil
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


def _rotate_rig(tmp_path: Path):
    repo = tmp_path / "repo"
    (repo / "bin").mkdir(parents=True)
    for org in ("acme", "sandbox"):
        (repo / "orgs" / org).mkdir(parents=True)
    for name in ("rotate-shared-secret.sh", "_flock.sh"):
        shutil.copy(ROOT / "bin" / name, repo / "bin" / name)
    _executable(
        repo / "bin" / "secrets.sh",
        """#!/usr/bin/env bash
set -eu
printf 'secrets %s\n' "$*" >> "$CALLS"
if [[ "$MODE" == existing ]]; then echo '  rotated exa_api_key'; else echo '  secret exa_api_key'; fi
""",
    )
    _executable(
        repo / "bin" / "deploy.sh",
        """#!/usr/bin/env bash
set -eu
printf 'deploy %s\n' "$*" >> "$CALLS"
""",
    )
    return repo


def _fake_rotate_docker(path: Path) -> None:
    _executable(
        path,
        """#!/usr/bin/env python3
import os
import sys

args = sys.argv[1:]
with open(os.environ["DOCKER_CALLS"], "a") as fh:
    fh.write(" ".join(args) + "\\n")
mode = os.environ.get("MODE", "initial")
key = os.environ.get("KEY", "exa_api_key")
if args[:2] == ["secret", "inspect"]:
    raise SystemExit(0 if mode in {"existing", "partial_initial"} else 1)
if args[:2] == ["service", "ls"]:
    if mode in {"existing", "partial_initial"}:
        print("acme_core")
    if mode == "partial_initial":
        print("sandbox_core")
    raise SystemExit(0)
if args[:2] == ["service", "inspect"]:
    svc = next((part for part in args if part.endswith("_core")), "")
    joined = " ".join(args)
    if "ContainerSpec.Image" in joined:
        print("ghcr.test/core:current")
        raise SystemExit(0)
    if "ContainerSpec.Secrets" in joined:
        if mode in {"existing", "partial_initial"} and svc == "acme_core":
            print(f"{key} {key}")
        raise SystemExit(0)
    provisioned = {"acme_core"}
    if mode == "partial_initial":
        provisioned.add("sandbox_core")
    raise SystemExit(0 if svc in provisioned else 1)
if args[:2] == ["service", "update"]:
    raise SystemExit(0)
raise SystemExit(90)
""",
    )


def _run_rotate(tmp_path: Path, mode: str, script_mode: str = "rotate"):
    repo = _rotate_rig(tmp_path)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    _fake_rotate_docker(fake_bin / "docker")
    calls = tmp_path / "calls"
    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "MODE": mode,
        "KEY": "exa_api_key",
        "CALLS": str(calls),
        "DOCKER_CALLS": str(calls),
        "HL_FLEET_LOCK_HELD": "1",
    }
    result = subprocess.run(
        ["bash", "bin/rotate-shared-secret.sh", "exa_api_key", script_mode],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    return result, calls.read_text() if calls.exists() else ""


def test_first_shared_exa_secret_rolls_provisioned_orgs_without_detaching(tmp_path):
    result, calls = _run_rotate(tmp_path, "initial", "initial")
    assert result.returncode == 0, result.stderr
    assert "initial rollout of exa_api_key to 1 services" in result.stdout
    assert "created exa_api_key" in result.stdout
    assert "secret-rm" not in calls
    assert "deploy acme ghcr.test/core:current" in calls
    assert "deploy sandbox" not in calls


def test_initial_rollout_still_covers_older_orgs_after_secret_exists(tmp_path):
    result, calls = _run_rotate(tmp_path, "partial_initial", "initial")
    assert result.returncode == 0, result.stderr
    assert "initial rollout of exa_api_key to 2 services" in result.stdout
    assert "service update --quiet --detach=false --secret-rm exa_api_key acme_core" in calls
    assert "deploy acme ghcr.test/core:current" in calls
    assert "deploy sandbox ghcr.test/core:current" in calls


def test_existing_shared_exa_secret_detaches_rotates_and_remounts(tmp_path):
    result, calls = _run_rotate(tmp_path, "existing")
    assert result.returncode == 0, result.stderr
    assert "services mounting exa_api_key: 1" in result.stdout
    assert "rotated exa_api_key" in result.stdout
    assert "service update --quiet --detach=false --secret-rm exa_api_key acme_core" in calls
    assert "deploy acme ghcr.test/core:current" in calls
