"""The acceptance operator cannot target another org or reset an existing account."""
import ast
import importlib.util
import json
import subprocess
from types import SimpleNamespace
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".github/scripts/slack-sso-manager.py"
spec = importlib.util.spec_from_file_location("slack_sso_manager", SCRIPT)
operator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(operator)
IMAGE = "ghcr.io/seekmi-technologies/hidden-layer:ola18test-test@sha256:abc"


def test_manager_compatibility_and_manual_read_only_workflow():
    ast.parse(SCRIPT.read_text(), feature_version=(3, 6))
    compile(operator.APP, "container-check", "exec")
    wf = yaml.load((ROOT / ".github/workflows/slack-sso-check.yml").read_text(),
                   Loader=yaml.BaseLoader)
    assert set(wf["on"]) == {"workflow_dispatch"}
    assert wf["permissions"] == {"contents": "read"}
    assert wf["concurrency"]["group"] == "deploy-ola18test"
    assert wf["jobs"]["check"]["environment"] == "production"
    assert set(wf["on"]["workflow_dispatch"]["inputs"]) == {"mode", "expected_image", "image_tag", "build_sha"}


@pytest.mark.parametrize("payload", [
    {"mode":"delete", "run_id":"1"}, {"mode":"inspect", "run_id":"1;exit"},
    {"mode":"prepare", "run_id":"1", "password":"x"*32},
    {"mode":"prepare", "run_id":"1", "expected_image":IMAGE, "password":"weak"},
    {"mode":"proof", "run_id":"1"},
])
def test_invalid_requests_stop_before_docker(monkeypatch, payload):
    monkeypatch.setattr(operator, "run", lambda *a: pytest.fail("docker must not run"))
    with pytest.raises(ValueError):
        operator.main(payload)


def _fake(monkeypatch, *, image=IMAGE, db="hl_ola18test", target="pg_password"):
    calls = []
    service = {"Spec":{"TaskTemplate":{
        "ContainerSpec":{"Image":image,
            "Env":["HL_PG_HOST=pg", "HL_PG_PORT=5432", "HL_PG_DBNAME="+db,
                   "HL_PG_USER=ola18test", "HL_PUBLIC_URL=https://ola18test.stevin.app",
                   "HL_SSO_BROKER_URL=https://connect.stevin.app"],
            "Secrets":[{"SecretName":"ola18test_pg_password", "File":{"Name":target}}]},
        "Placement":{"Constraints":["node.role==worker", "node.labels.landlock==true"]}}}}

    def run(args, value=None):
        calls.append((args, value))
        if args[:3] == ["docker", "service", "inspect"]:
            assert args[3] == "ola18test_core"
            return json.dumps([service])
        if args[:3] == ["docker", "service", "ps"]:
            return "Complete 1 second ago"
        if args[:3] == ["docker", "service", "logs"]:
            return 'OLA18_PROOF {"fixture_created":true}'
        return "ok"
    monkeypatch.setattr(operator, "run", run)
    return calls


@pytest.mark.parametrize("overrides", [
    {"image":"untrusted.example/image:tag"}, {"db":"hl_acme"}, {"target":"wrong"},
])
def test_wrong_registry_database_or_mount_never_creates_a_task(monkeypatch, overrides):
    calls = _fake(monkeypatch, **overrides)
    with pytest.raises(ValueError):
        operator.main({"mode":"inspect", "run_id":"1"})
    assert len(calls) == 1


def test_changed_image_is_refused_before_any_fixture_mutation(monkeypatch):
    calls = _fake(monkeypatch)
    with pytest.raises(ValueError):
        operator.main({"mode":"prepare", "run_id":"1", "expected_image":IMAGE+"changed",
                       "password":"secret-"*5})
    assert len(calls) == 1


def test_prepare_uses_password_stdin_and_only_private_narrow_task_mounts(monkeypatch, capsys):
    calls = _fake(monkeypatch)
    password = "secret-"*5
    operator.main({"mode":"prepare", "run_id":"123", "expected_image":IMAGE,
                   "password":password})
    assert password not in capsys.readouterr().out
    assert all(password not in str(args) for args, value in calls)
    secret_create = next((args, value) for args, value in calls
                         if args[:3] == ["docker", "secret", "create"])
    assert secret_create[1] == password
    task = next(args for args, value in calls if args[:3] == ["docker", "service", "create"])
    assert "--publish" not in task
    mounts = [task[i+1] for i, x in enumerate(task) if x == "--secret"]
    assert mounts == ["source=ola18test_pg_password,target=pg_password",
                      "source=ola18-sso-check-123-password,target=test_password"]
    assert "node.labels.landlock==true" in task
    assert "--limit-memory" in task
    assert calls[-2][0] == ["docker", "service", "rm", "ola18-sso-check-123"]
    assert calls[-1][0] == ["docker", "secret", "rm", "ola18-sso-check-123-password"]


def test_proof_has_no_password_secret_or_account_creation_mode(monkeypatch):
    calls = _fake(monkeypatch)
    operator.main({"mode":"proof", "run_id":"123", "expected_image":IMAGE})
    task = next(args for args, value in calls if args[:3] == ["docker", "service", "create"])
    assert task[-1] == "proof"
    assert "source=ola18-sso-check-123-password,target=test_password" not in task
    assert not any(args[:2] == ["docker", "secret"] for args, value in calls)


@pytest.mark.parametrize("ending", ["", "\n", "\r\n"])
def test_runner_normalizes_key_newline_and_redacts_ssh_failure(monkeypatch, capsys, ending):
    wf = yaml.load((ROOT / ".github/workflows/slack-sso-check.yml").read_text(),
                   Loader=yaml.BaseLoader)
    shell = wf["jobs"]["check"]["steps"][1]["run"]
    script = shell.split("python3 - <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    key = "TEST-SSH-KEY" + ending
    for name, value in {"MODE":"inspect", "EXPECTED_IMAGE":"", "SSH_KEY":key,
            "TEST_PASSWORD":"test-secret-password", "SSH_USER":"operator",
            "SSH_HOST":"test-host", "GITHUB_RUN_ID":"123"}.items():
        monkeypatch.setenv(name, value)

    def ssh(args, **kwargs):
        assert args[0] == "ssh"
        path = Path(args[args.index("-i")+1])
        assert path.read_bytes() == b"TEST-SSH-KEY\n"
        assert path.stat().st_mode & 0o777 == 0o600
        assert "password" not in json.loads(kwargs["input"])
        return SimpleNamespace(returncode=255, stdout="", stderr=
            key + " test-secret-password test-host: connection failed\n")
    monkeypatch.setattr(subprocess, "run", ssh)
    with pytest.raises(SystemExit) as exc:
        exec(compile(script, "runner", "exec"), {})
    assert exc.value.code == 255
    out = capsys.readouterr().out
    assert "connection failed" in out and "exit 255" in out
    assert "TEST-SSH-KEY" not in out and "test-secret-password" not in out
