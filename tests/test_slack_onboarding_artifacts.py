"""Only the explicit Slack onboarding org can deploy without artifact storage."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("org", "config", "secret_present", "outcome"),
    [
        ("slackonboardtest", '[deploy]\nartifact_store = "disabled"\n', False, 0),
        ("slackonboardtest", '[deploy]\nartifact_store = "disabled"\n', True, 1),
        ("slackonboardtest", '[env]\nartifact_store = "disabled"\n', False, 1),
        ("otherorg", '[deploy]\nartifact_store = "disabled"\n', False, 1),
    ],
)
def test_artifact_opt_out_is_scoped(tmp_path, org, config, secret_present, outcome):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shutil.copy(ROOT / "bin" / "_blob.sh", bin_dir)
    org_dir = tmp_path / "orgs" / org
    org_dir.mkdir(parents=True)
    (org_dir / "config.toml").write_text(config)
    docker = bin_dir / "docker"
    docker.write_text(
        '#!/bin/sh\n[ "$1 $2" = "secret inspect" ] && '
        '[ "$3" = "slackonboardtest_blob_secret_key" ] && [ "$FAKE_SECRET" = 1 ]\n'
    )
    docker.chmod(0o755)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_SECRET": str(int(secret_present))}
    result = subprocess.run(
        ["bash", "-c", 'source "$1"; hl_blob_ensure "$2"', "test", str(bin_dir / "_blob.sh"), org],
        env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == outcome, result.stderr
    assert ("artifact store disabled" in result.stdout) == (outcome == 0)
    if secret_present:
        assert "has artifact credentials" in result.stderr
