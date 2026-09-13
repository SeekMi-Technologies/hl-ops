"""Exercise the real image-only shell path against network-free command fixtures."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".github/scripts/deploy-mark12-candidate.sh"
IMAGE = "ghcr.io/seekmi-technologies/hidden-layer@sha256:"
OLD, NEW, OTHER = (IMAGE + letter * 64 for letter in "abc")
SHA, OLD_SHA = "d" * 40, "e" * 40

# The fixture exposes just the operations this rollout is allowed to perform.
DRIVER = r'''
import json, os, pathlib, sys, urllib.parse
path = pathlib.Path(os.environ["FIXTURE_STATE"])
data = json.loads(path.read_text())
tool, args = pathlib.Path(sys.argv[0]).name, sys.argv[1:]
assert os.environ.get("DOCKER_HOST") == "unix:///var/run/docker.sock"
assert "DOCKER_CONTEXT" not in os.environ
data["calls"].append([tool] + args)
def finish(output="", code=0):
    path.write_text(json.dumps(data))
    print(output)
    sys.exit(code)
if tool == "sleep": finish()
if tool == "curl":
    if "--unix-socket" in args:
        assert args[args.index("--unix-socket")+1] == "/var/run/docker.sock"
        url = urllib.parse.urlparse(args[-1])
        assert url.path == "/v1.45/services/mark12_core/update"
        query = urllib.parse.parse_qs(url.query)
        assert query["registryAuthFrom"] == ["spec"]
        spec = json.load(sys.stdin)
        target = spec["TaskTemplate"]["ContainerSpec"]["Image"]
        # Race at the final read-to-write boundary, not earlier during preflight.
        if ((target == data["new"] and data.get("cas_race"))
                or (target == data["old"] and data.get("rollback_cas_race"))):
            data["current"], data["version"] = data["other"], 999
        if query["version"] != [str(data.get("version", 20))]: finish(code=22)
        data["current"] = target
        data["version"] = data.get("version", 20) + 1
        data.setdefault("writes", []).append(target)
        if target == data["new"] and data.get("during_update_drift"):
            data["live_db"], data["version"] = "changed-during-update", 999
        if target == data["new"] and data.get("update_fail"):
            data["rollout_state"] = "paused"
            if data.get("concurrent_update"): data["current"] = data["other"]
        else:
            data["rollout_state"] = "completed"
        if target == data["new"] and data.get("auto_rollback"):
            data["current"], data["rollout_state"] = data["old"], "rollback_completed"
        finish("{}")
    image = data["current"]
    if image == data["new"] and data.get("health_fail"): finish(code=22)
    if args[-1].endswith("/version"):
        finish(json.dumps({"build": data["sha"] if image == data["new"] else data["old_sha"]}))
    finish("ok")
if args[:2] == ["service", "ls"]: finish("mark12_core\nembedder\nother_core")
if args[0] == "version": finish("1.45")
if args[:2] == ["service", "inspect"]:
    if args[3] in ("{{json .Spec}}", "{{json .}}"):
        spec = {"Name": "mark12_core", "TaskTemplate": {"ContainerSpec": {"Image": data["current"],
                           "Env": ["HL_PG_DBNAME=" + data.get("live_db", "mark12")]}}}
        finish(json.dumps(spec if args[3] == "{{json .Spec}}" else
                          {"Spec": spec, "Version": {"Index": data.get("version", 20)}}))
    if args[3] == "{{.UpdateStatus.State}}": finish(data.get("rollout_state", "completed"))
    if "ContainerSpec.Image" in args[3]: finish(data["current"])
    if "ContainerSpec.Env" in args[3]:
        finish(json.dumps(["HL_PG_HOST=fixture", "HL_PG_PORT=5432", "HL_PG_DBNAME="
                           + data.get("live_db", "mark12"), "HL_PG_USER=mark12"]))
    if args[3] == "{{.Version.Index}}": finish(str(data.get("version", 20)))
    finish("\n".join(name + " " + str(data.get("other_version", 10)) for name in args[4:]))
if args[0] == "pull": finish()
if args[:2] == ["image", "inspect"]:
    finish(json.dumps(["HL_BUILD_SHA=" + data.get("image_sha", data["sha"])]))
if args[0] == "run" and args[-1] == "db-state":
    if data.get("race"): data["current"] = data["other"]
    if data.get("shared_race"): data["other_version"] = 11
    if data.get("own_spec_race"): data["version"] = 21
    finish(data.get("schema", "applied=head1\npending=0\ndowntime=0\nhead=head1\nahead=\n"),
           data.get("schema_exit", 0))
finish("unexpected fixture command: " + repr([tool] + args), 99)
'''


@pytest.fixture
def rollout(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    helper = bin_dir / "_pgenv.sh"
    helper.write_text("hl_pg_env() { printf '%s\\n' HL_PG_HOST=fixture HL_PG_PORT=5432 "
                      "HL_PG_DBNAME=mark12 HL_PG_USER=mark12; }\n"
                      "hl_pg_password() { printf '%s' fixture-password; }\n")
    for name in ("docker", "curl", "sleep"):
        path = bin_dir / name
        path.write_text("#!" + sys.executable + "\n" + DRIVER)
        path.chmod(0o755)
    timeout = bin_dir / "timeout"
    timeout.write_text('#!/bin/sh\nshift\nexec "$@"\n')
    timeout.chmod(0o755)
    state = tmp_path / "state.json"

    def run(**overrides):
        data = dict(current=OLD, old=OLD, new=NEW, other=OTHER, sha=SHA, old_sha=OLD_SHA, calls=[])
        data.update(overrides)
        state.write_text(json.dumps(data))
        result = subprocess.run(["bash", str(SCRIPT), NEW, OLD, SHA], text=True,
                                capture_output=True, timeout=30,
                                env={**os.environ, "HL_OPS_ROOT": str(tmp_path),
                                     "DOCKER_HOST": "tcp://wrong-daemon:2375", "DOCKER_CONTEXT": "wrong",
                                     "FIXTURE_STATE": str(state),
                                     "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"]})
        return result, json.loads(state.read_text())
    return run


def updates(data):
    return data.get("writes", [])


def test_only_mark12_image_changes_after_all_preflight_gates(rollout):
    result, data = rollout()
    assert result.returncode == 0, result.stdout + result.stderr
    assert data["current"] == NEW
    assert updates(data) == [NEW]
    assert "all other service versions are unchanged" in result.stdout
    assert not any("db-upgrade" in call or "stack" in call for call in data["calls"])


@pytest.mark.parametrize("override", [
    {"current": OTHER}, {"image_sha": "f" * 40}, {"race": True}, {"shared_race": True},
    {"own_spec_race": True}, {"live_db": "not-mark12"},
    {"schema_exit": 1, "schema": "fixture-secret provider payload"},
    {"schema": "applied=head1\npending=1\ndowntime=0\nhead=head1\nahead=\n"},
    {"schema": "applied=head1\npending=0\ndowntime=1\nhead=head1\nahead=\n"},
    {"schema": "applied=head1\npending=0\ndowntime=0\nhead=head1\nahead=newer\n"},
    {"schema": "applied=old\npending=0\ndowntime=0\nhead=head1\nahead=\n"},
    {"schema": "applied=head1\npending=0\npending=0\ndowntime=0\nhead=head1\nahead=\n"},
    {"schema": "malformed fixture-secret"},
])
def test_incompatible_or_drifted_state_never_updates_any_service(rollout, override):
    result, data = rollout(**override)
    assert result.returncode != 0
    assert updates(data) == []
    assert "fixture-secret" not in result.stdout + result.stderr


@pytest.mark.parametrize("failure", ["health_fail", "update_fail"])
def test_failed_rollout_restores_and_verifies_only_captured_image(rollout, failure):
    result, data = rollout(**{failure: True})
    assert result.returncode != 0 and data["current"] == OLD
    assert updates(data) == [NEW, OLD]
    assert "Rollback verified" in result.stderr


def test_concurrent_image_change_is_never_overwritten_by_rollback(rollout):
    result, data = rollout(update_fail=True, concurrent_update=True)
    assert result.returncode != 0 and data["current"] == OTHER
    assert len(updates(data)) == 1
    assert "Rollback NOT verified" in result.stderr


def test_config_change_during_blocking_rollout_is_not_accepted_as_baseline(rollout):
    result, data = rollout(during_update_drift=True)
    assert result.returncode != 0 and len(updates(data)) == 1
    assert "PASS:" not in result.stdout
    assert "Rollback NOT verified" in result.stderr


def test_atomic_version_guard_rejects_last_check_to_update_race(rollout):
    result, data = rollout(cas_race=True)
    assert result.returncode != 0 and data["current"] == OTHER
    assert updates(data) == [] and "PASS:" not in result.stdout


def test_atomic_version_guard_rejects_last_check_to_rollback_race(rollout):
    result, data = rollout(health_fail=True, rollback_cas_race=True)
    assert result.returncode != 0 and data["current"] == OTHER
    assert updates(data) == [NEW]
    assert "Rollback NOT verified" in result.stderr


def test_swarm_automatic_rollback_is_verified_without_an_extra_write(rollout):
    result, data = rollout(auto_rollback=True)
    assert result.returncode != 0 and data["current"] == OLD
    assert updates(data) == [NEW]
    assert "Rollback verified" in result.stderr


def test_workflow_opt_in_cannot_enter_general_deploy():
    workflow = yaml.load((ROOT / ".github/workflows/deploy.yml").read_text(), Loader=yaml.BaseLoader)
    assert workflow["on"]["workflow_dispatch"]["inputs"]["mark12_core_only"]["default"] == "false"
    assert workflow["on"]["workflow_dispatch"]["inputs"]["mark12_live_candidate"]["default"] == "false"
    assert workflow["on"]["push"]["branches"] == ["main"]
    steps = workflow["jobs"]["deploy"]["steps"]
    general = next(step for step in steps if step.get("name") == "Deploy over SSH")
    target = next(step for step in steps if step.get("id") == "target")
    candidate = next(step for step in steps if step.get("name") == "Deploy guarded MARK12 image-only candidate")
    live = next(step for step in steps if step.get("name") == "Deploy guarded MARK12 GPT-Live candidate")
    for step in (general, target):
        assert "!inputs.mark12_core_only" in step["if"]
        assert "!inputs.mark12_live_candidate" in step["if"]
    assert "workflow_dispatch" in candidate["if"] and "inputs.mark12_core_only" in candidate["if"]
    assert '"$ORG" == mark12' in candidate["run"]
    assert "rsync" not in candidate["run"] and "bin/deploy.sh" not in candidate["run"]
    assert candidate["timeout-minutes"] == "40"
    assert "workflow_dispatch" in live["if"] and "inputs.mark12_live_candidate" in live["if"]
    assert '"$ORG" == mark12' in live["run"]
    assert "deploy-mark12-live-candidate.sh" in live["run"]
    assert "rsync" not in live["run"] and "bin/deploy.sh" not in live["run"]
    assert live["timeout-minutes"] == "40"


def test_live_candidate_is_migration_guarded_and_never_touches_shared_services():
    script = (ROOT / ".github/scripts/deploy-mark12-live-candidate.sh").read_text()
    assert "service=mark12_core" in script
    assert "db-plan" in script and "db-check" in script
    assert "db-backup.sh" in script and "db-upgrade" in script and "db-state" in script
    assert "services/mark12_core/update?version=" in script
    assert "other_versions" in script and "shared service state" in script.lower()
    assert "before_settings" in script and "compatible candidate image" in script
    assert "embedder.sh" not in script and "secrets.sh" not in script
    assert "docker stack deploy" not in script and "docker service update" not in script
