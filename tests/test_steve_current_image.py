"""Exercise the workflow shell with local command fakes; never contact a fleet."""
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("org,current,requested,expected", [
    ("steve", "registry/app@sha256:abc", "CURRENT", "registry/app@sha256:abc"),
    ("steve", "registry/app:release@sha256:abc", "CURRENT", "registry/app:release@sha256:abc"),
    ("acme", "registry/app@sha256:abc", "CURRENT", "registry/app@sha256:abc"),
    ("acme", "registry/app:release@sha256:abc", "CURRENT", "registry/app:release@sha256:abc"),
    ("larry1", "registry/app:release@sha256:abc", "CURRENT", "registry/app:release"),
    ("other", "registry/app:release@sha256:abc", "CURRENT", "registry/app:release"),
    ("other", "registry/app@sha256:abc", "CURRENT", "registry/app"),
    ("steve", "", "CURRENT", None),
    ("acme", "", "CURRENT", None),
    ("steve", "registry/app:old", "registry/app:new", "registry/app:new"),
    ("acme", "registry/app:old", "registry/app:new", "registry/app:new"),
])
def test_config_deploy_keeps_acme_steve_digests_and_other_org_behavior(tmp_path, org, current, requested, expected):
    workflow = yaml.safe_load((ROOT / ".github/workflows/deploy.yml").read_text())
    step = next(s for s in workflow["jobs"]["deploy"]["steps"] if s.get("name") == "Deploy over SSH")
    script = re.sub(r"\$\{\{.*?\}\}", "fixture", step["run"])
    script = script.replace("~/hl-ops", str(tmp_path))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    commands = {
        "rsync": "exit 0",
        "ssh": 'bash -c "${@: -1}"',
        "docker": 'if [[ "$1 $2" == "service inspect" ]]; then printf "%s" "$FAKE_IMAGE"; fi',
        "deploy.sh": 'printf "%s\\n%s\\n" "$1" "$2" > "$CAPTURE"',
    }
    for name, body in commands.items():
        path = bindir / name
        path.write_text("#!/bin/bash\n" + body + "\n")
        path.chmod(0o755)
    capture = tmp_path / "result"
    env = {**os.environ, "PATH": str(bindir) + ":" + os.environ["PATH"],
           "ORG": org, "IMAGE_TAG": requested, "SSH_KEY": "fixture", "SOPS_AGE_KEY": "fixture",
           "FAKE_IMAGE": current, "CAPTURE": str(capture)}
    result = subprocess.run(["bash", "-e", "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    if expected is None:
        assert not capture.exists()
    else:
        assert capture.read_text().splitlines() == [org, expected]
