"""Shared Live persistence and create-only delivery, without credentials or a fleet."""
import ast
import base64
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SETTER = ROOT / ".github/scripts/set-shared-live-secret.py"
VALUE = "sk-fixture-live-provider-123456789"
AGE_KEY = "AGE-SECRET-KEY-fixture"


def _enc(raw):
    return "ENC:" + base64.b64encode(raw.encode()).decode()


def _exe(path, body):
    path.write_text(body, encoding="utf-8")
    path.chmod(0o700)


@pytest.fixture
def fake_bin(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _exe(bindir / "sops", '''#!/usr/bin/env python3
import base64, os, pathlib, sys
if os.environ.get("SOPS_FAIL"):
    print(os.environ.get("SOPS_PAYLOAD", "sensitive-error"), file=sys.stderr)
    raise SystemExit(7)
if os.environ.get("SOPS_PAYLOAD") is not None:
    sys.stdout.write(os.environ["SOPS_PAYLOAD"])
    raise SystemExit(0)
raw = sys.stdin.buffer.read()
# The manager setter writes only the public policy in its temporary directory.
assert set(p.name for p in pathlib.Path.cwd().iterdir()) == {".sops.yaml"}
assert os.environ["SOPS_AGE_KEY"].encode() not in pathlib.Path(".sops.yaml").read_bytes()
if "--decrypt" in sys.argv:
    assert raw.startswith(b"ENC:")
    sys.stdout.buffer.write(base64.b64decode(raw[4:]))
else:
    sys.stdout.buffer.write(b"ENC:" + base64.b64encode(raw))
''')
    return bindir


def _payload(**overrides):
    body = {
        "scope": "shared", "key": "realtime_api_key", "value": VALUE,
        "overwrite": False, "sops_age_key": AGE_KEY,
        "ciphertext": _enc("# keep comment\ndeepseek_api_key=old-shared\noptional=\n"),
        "sops_config": "creation_rules: []\n",
    }
    body.update(overrides)
    return body


def _set(fake_bin, payload):
    return subprocess.run(
        [sys.executable, str(SETTER)], input=json.dumps(payload), text=True,
        env={**os.environ, "PATH": str(fake_bin) + os.pathsep + os.environ["PATH"]},
        capture_output=True, check=False,
    )


def test_shared_setter_preserves_unrelated_values_empty_fields_and_comments(fake_bin):
    result = _set(fake_bin, _payload())
    assert result.returncode == 0, result.stderr
    raw = base64.b64decode(result.stdout[4:]).decode()
    assert raw == ("# keep comment\ndeepseek_api_key=old-shared\noptional=\n"
                   "realtime_api_key=" + VALUE + "\n")
    assert VALUE not in result.stdout + result.stderr
    assert AGE_KEY not in result.stdout + result.stderr


def test_same_value_is_byte_idempotent_and_different_value_needs_explicit_overwrite(fake_bin):
    existing = _enc("realtime_api_key=" + VALUE + "\nother=kept\n")
    result = _set(fake_bin, _payload(ciphertext=existing))
    assert result.returncode == 0
    assert result.stdout == existing
    other = _enc("realtime_api_key=sk-other-provider\noptional=\n")
    result = _set(fake_bin, _payload(ciphertext=other))
    assert result.returncode == 2
    assert "refusing overwrite" in result.stderr
    assert result.stdout == ""
    result = _set(fake_bin, _payload(ciphertext=other, overwrite=True))
    assert result.returncode == 0
    assert base64.b64decode(result.stdout[4:]).decode() == (
        "realtime_api_key=" + VALUE + "\noptional=\n")


@pytest.mark.parametrize("override", [
    {"scope": "org"}, {"key": "deepseek_api_key"}, {"value": ""},
    {"value": "sk-with whitespace"}, {"value": None}, {"overwrite": "false"},
    {"sops_age_key": ""}, {"ciphertext": ""},
    {"ciphertext": "not-encrypted-" + VALUE},
    {"ciphertext": _enc("optional=\noptional=duplicate\n")},
])
def test_shared_setter_fails_closed(fake_bin, override):
    result = _set(fake_bin, _payload(**override))
    assert result.returncode == 2
    assert result.stdout == ""
    assert VALUE not in result.stderr and AGE_KEY not in result.stderr


def test_new_helpers_parse_as_manager_python36():
    for relative in (".github/scripts/set-shared-live-secret.py",
                     ".github/scripts/run-shared-live-secret.py",
                     "bin/ensure-shared-live-secret.py"):
        ast.parse((ROOT / relative).read_text(), feature_version=(3, 6))


def test_runner_streams_payload_and_saves_only_ciphertext(tmp_path, fake_bin):
    repo = tmp_path / "repo"
    (repo / ".github/scripts").mkdir(parents=True)
    (repo / "shared").mkdir()
    for name in ("set-shared-live-secret.py", "run-shared-live-secret.py"):
        shutil.copy(ROOT / ".github/scripts" / name, repo / ".github/scripts" / name)
    (repo / ".sops.yaml").write_text("creation_rules: []\n")
    target = repo / "shared/secrets.enc"
    target.write_text(_payload()["ciphertext"])
    _exe(fake_bin / "ssh", '''#!/usr/bin/env python3
import os, subprocess, sys
raw = sys.stdin.buffer.read()
assert "REALTIME_API_KEY" not in os.environ
assert "SOPS_AGE_KEY" not in os.environ
done = subprocess.run(sys.argv[-1], shell=True, input=raw, capture_output=True)
sys.stdout.buffer.write(done.stdout)
raise SystemExit(done.returncode)
''')
    result = subprocess.run(
        [sys.executable, ".github/scripts/run-shared-live-secret.py"], cwd=repo,
        capture_output=True, text=True, check=False,
        env={**os.environ, "PATH": str(fake_bin) + os.pathsep + os.environ["PATH"],
             "REALTIME_API_KEY": VALUE, "SOPS_AGE_KEY": AGE_KEY,
             "SSH_USER": "operator", "SSH_HOST": "fixture.invalid", "OVERWRITE": "false"},
    )
    assert result.returncode == 0, result.stderr
    assert "realtime_api_key=" + VALUE in base64.b64decode(target.read_text()[4:]).decode()
    for path in repo.rglob("*"):
        if path.is_file():
            assert VALUE.encode() not in path.read_bytes()
            assert AGE_KEY.encode() not in path.read_bytes()
    assert result.stdout == result.stderr == ""


@pytest.mark.parametrize("mode,plain,rc,creates", [
    ("absent", "deepseek_api_key=unrelated\nrealtime_api_key=" + VALUE + "\n", 0, 1),
    ("exists", "realtime_api_key=" + VALUE + "\n", 0, 0),
    ("absent", "deepseek_api_key=unrelated\n", 0, 0),
    ("absent", "realtime_api_key=\n", 0, 0),
    ("race", "realtime_api_key=" + VALUE + "\n", 0, 1),
    ("failed", "realtime_api_key=" + VALUE + "\n", 2, 1),
    ("absent", "realtime_api_key=a\nrealtime_api_key=b\n", 2, 0),
])
def test_materialization_is_narrow_create_only_and_race_safe(
    tmp_path, fake_bin, mode, plain, rc, creates
):
    calls = tmp_path / "calls"
    state = tmp_path / "created"
    _exe(fake_bin / "docker", '''#!/usr/bin/env python3
import os, pathlib, sys
args = sys.argv[1:]
assert args[:2] in (["secret", "inspect"], ["secret", "create"])
assert args[2] == "realtime_api_key"
with open(os.environ["CALLS"], "a") as out:
    out.write(" ".join(args) + "\\n")
state = pathlib.Path(os.environ["STATE"])
mode = os.environ["MODE"]
if args[1] == "inspect":
    raise SystemExit(0 if mode == "exists" or state.exists() else 1)
raw = sys.stdin.buffer.read()
assert raw.decode() in os.environ["SOPS_PAYLOAD"]
if mode != "failed":
    state.touch()
raise SystemExit(1 if mode in ("race", "failed") else 0)
''')
    result = subprocess.run(
        ["bash", "bin/secrets.sh", "shared-live"], cwd=ROOT,
        capture_output=True, text=True, check=False,
        env={**os.environ, "PATH": str(fake_bin) + os.pathsep + os.environ["PATH"],
             "SOPS_PAYLOAD": plain, "CALLS": str(calls), "STATE": str(state), "MODE": mode},
    )
    assert result.returncode == rc, result.stderr
    recorded = calls.read_text()
    assert recorded.count("secret create") == creates
    assert VALUE not in result.stdout + result.stderr + recorded
    assert "unrelated" not in recorded


def test_sops_failure_cannot_be_mistaken_for_an_optional_missing_key(tmp_path, fake_bin):
    _exe(fake_bin / "docker", "#!/bin/sh\nexit 1\n")
    result = subprocess.run(
        ["bash", "bin/secrets.sh", "shared-live"], cwd=ROOT,
        capture_output=True, text=True, check=False,
        env={**os.environ, "PATH": str(fake_bin) + os.pathsep + os.environ["PATH"],
             "SOPS_FAIL": "1", "SOPS_PAYLOAD": VALUE},
    )
    assert result.returncode == 2
    assert VALUE not in result.stdout + result.stderr


@pytest.mark.parametrize("scope", ["shared", "org"])
def test_provision_keeps_existing_shared_and_legacy_voice_secret_objects(tmp_path, fake_bin, scope):
    _exe(fake_bin / "docker", '''#!/usr/bin/env python3
import sys
assert sys.argv[1:] == ["secret", "inspect", "realtime_api_key"]
''')
    result = subprocess.run(
        ["bash", "bin/secrets.sh", scope] + (["probe"] if scope == "org" else []),
        cwd=ROOT, capture_output=True, text=True, check=False,
        env={**os.environ, "PATH": str(fake_bin) + os.pathsep + os.environ["PATH"],
             "SOPS_PAYLOAD": "realtime_api_key=" + VALUE + "\n"},
    )
    assert result.returncode == 0, result.stderr
    assert "kept" in result.stdout
    assert VALUE not in result.stdout + result.stderr


def test_workflow_is_manual_fixed_source_and_ciphertext_only():
    path = ROOT / ".github/workflows/shared-live-secret.yml"
    workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
    assert set(workflow["on"]) == {"workflow_dispatch"}
    assert set(workflow["on"]["workflow_dispatch"]["inputs"]) == {"overwrite"}
    steps = workflow["jobs"]["set"]["steps"]
    assert steps[1]["env"]["REALTIME_API_KEY"] == "${{ secrets.REALTIME_API_KEY }}"
    commands = "\n".join(s.get("run", "") for s in steps)
    assert "git add -- shared/secrets.enc" in commands
    assert "payload.json" not in commands
    assert "deploy.sh" not in commands


ENSURE = ROOT / "bin/ensure-shared-live-secret.py"


def _ensure(tmp_path, *args, existing=(), org_deploy="", fleet="", shared=None):
    """Run the create-only helper in a copy of the repo layout against fake docker and sops."""
    repo = tmp_path / "repo"
    (repo / "bin").mkdir(parents=True)
    (repo / "shared").mkdir()
    (repo / "orgs" / "probe").mkdir(parents=True)
    shutil.copy(ENSURE, repo / "bin" / ENSURE.name)
    (repo / "shared" / "secrets.enc").write_text("ciphertext")
    (repo / "base.toml").write_text("[fleet]\n" + fleet + "\n[env]\nlive_secret = \"ignored\"\n")
    (repo / "orgs" / "probe" / "config.toml").write_text(
        "[env]\nlive_secret = \"ignored\"\n\n[deploy]\n" + org_deploy)
    bindir = tmp_path / "fake"
    bindir.mkdir()
    state = tmp_path / "docker-secrets"
    state.mkdir()
    for name in existing:
        (state / name).write_text("old-value")
    _exe(bindir / "docker", f'''#!/usr/bin/env python3
import pathlib, sys
state = pathlib.Path({str(state)!r})
assert sys.argv[1] == "secret"
if sys.argv[2] == "inspect":
    raise SystemExit(0 if (state / sys.argv[3]).exists() else 1)
assert sys.argv[2] == "create" and sys.argv[4] == "-"
assert not (state / sys.argv[3]).exists()
(state / sys.argv[3]).write_text(sys.stdin.read())
''')
    payload = "deepseek_api_key=other\nrealtime_api_key=" + VALUE + "\n" if shared is None else shared
    _exe(bindir / "sops", "#!/usr/bin/env python3\nimport sys\nsys.stdout.write(" + repr(payload) + ")\n")
    done = subprocess.run(
        [sys.executable, str(repo / "bin" / ENSURE.name), *args],
        env={**os.environ, "PATH": str(bindir) + os.pathsep + os.environ["PATH"]},
        capture_output=True, text=True, check=False,
    )
    assert VALUE not in done.stdout + done.stderr
    return done, {p.name: p.read_text() for p in state.iterdir()}


def test_ensure_creates_the_versioned_secret_an_org_asks_for_and_keeps_the_old_one(tmp_path):
    done, secrets = _ensure(tmp_path, "probe", existing=["realtime_api_key"],
                            org_deploy='live_secret = "realtime_api_key_20261212"  # new key\n')
    assert done.returncode == 0, done.stderr
    assert secrets == {"realtime_api_key": "old-value", "realtime_api_key_20261212": VALUE}


def test_ensure_never_changes_an_existing_secret_and_defaults_to_the_bare_name(tmp_path):
    done, secrets = _ensure(tmp_path / "a", "probe", existing=["realtime_api_key"])
    assert done.returncode == 0 and secrets == {"realtime_api_key": "old-value"}
    done, secrets = _ensure(tmp_path / "b", existing=["realtime_api_key"])
    assert done.returncode == 0 and secrets == {"realtime_api_key": "old-value"}
    done, secrets = _ensure(tmp_path / "c", "probe", existing=["realtime_api_key_v2"],
                            fleet='live_secret = "realtime_api_key_v2"')
    assert done.returncode == 0 and secrets == {"realtime_api_key_v2": "old-value"}
    done, secrets = _ensure(tmp_path / "d", "probe",
                            org_deploy='live_secret = "realtime_api_key"\n',
                            fleet='live_secret = "realtime_api_key_v2"')
    assert done.returncode == 0 and secrets == {"realtime_api_key": VALUE}


@pytest.mark.parametrize("kwargs", [
    {"org_deploy": 'live_secret = "deepseek_api_key"\n'},
    {"org_deploy": 'live_secret = "realtime_api_key_"\n'},
    {"org_deploy": "live_secret = 'realtime_api_key_v2'\n"},
    {"org_deploy": 'live_secret = "realtime_api_key_v2"\n', "shared": "deepseek_api_key=other\n"},
])
def test_ensure_fails_closed_without_creating_anything(tmp_path, kwargs):
    done, secrets = _ensure(tmp_path, "probe", **kwargs)
    assert done.returncode == 2 and secrets == {}
    assert done.stderr.strip() == "shared Live materialization refused"


def test_ensure_rejects_a_bad_org_argument(tmp_path):
    done, secrets = _ensure(tmp_path, "../probe")
    assert done.returncode == 2 and secrets == {}
