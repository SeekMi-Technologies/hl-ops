"""MARK13-only GPT-Live A1 candidate deployment contract."""

import hashlib
import json
import os
import subprocess
import sys
import tarfile
import textwrap
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".github/scripts/deploy-mark13-live-candidate.sh"
IMAGE = "ghcr.io/seekmi-technologies/hidden-layer@sha256:"
OLD, NEW = (IMAGE + letter * 64 for letter in "ab")
SHA = "c" * 40
AUTHORS = '{"ou_fixture":"larry-ziyue-yin"}'
MEDIA_ORIGINS = '["https://langfuse-prod-us-media.s3.us-west-2.amazonaws.com"]'


def test_mark13_renders_gpt_live_a1_identity_and_current_fleet_envelope():
    rendered = subprocess.run(
        [sys.executable, "bin/render.py", "mark13", "test:tag"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=True,
    )
    spec = json.loads(rendered.stdout)
    core = spec["services"]["core"]
    env = core["environment"]
    assert env["HL_REALTIME_PROTOCOL"] == "live"
    assert env["HL_REALTIME_LIVE_MODEL"] == "gpt-live-1"
    assert env["HL_REALTIME_HIDE_ENABLED"] == "true"
    assert env["HL_REALTIME_AUDIO_RECORDING_ENABLED"] == "true"
    assert env["HL_LANGFUSE_MEDIA_UPLOAD_ORIGINS"] == MEDIA_ORIGINS
    assert tomllib.loads((ROOT / "orgs/mark12/config.toml").read_text())["env"].get(
        "HL_REALTIME_AUDIO_RECORDING_ENABLED", "false"
    ) == "false"
    assert env["HL_REALTIME_MAX_SESSION_SECONDS"] == "900"
    assert env["HL_REALTIME_LIVE_DAILY_SECONDS_LIMIT"] == "7200"
    assert json.loads(env["HL_GITHUB_AUTHORS"]) == {}
    assert spec["services"]["core"]["environment"]["HL_TENANT_ID"] == "mark13"
    assert tomllib.loads((ROOT / "orgs/mark12/config.toml").read_text())["env"].get(
        "HL_REALTIME_PROTOCOL"
    ) is None
    deploy = core["deploy"]
    assert "node.labels.landlock==true" in deploy["placement"]["constraints"]
    assert deploy["resources"] == {
        "limits": {"memory": "1280M"},
        "reservations": {"memory": "768M"},
    }
    assert "embedder" not in spec["services"]


def test_candidate_workflow_is_explicit_and_cannot_enter_general_deploy():
    workflow = yaml.load(
        (ROOT / ".github/workflows/deploy.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    assert inputs["mark13_live_candidate"]["default"] == "false"
    assert inputs["mark13_allow_live_migration"]["default"] == "false"
    assert workflow["on"]["push"]["branches"] == ["main"]
    steps = workflow["jobs"]["deploy"]["steps"]
    target = next(step for step in steps if step.get("id") == "target")
    candidate = next(
        step
        for step in steps
        if step.get("name") == "Deploy guarded MARK13 GPT-Live A1 candidate"
    )
    general = next(step for step in steps if step.get("name") == "Deploy over SSH")
    assert "!inputs.mark13_live_candidate" in target["if"]
    assert "!inputs.mark13_live_candidate" in general["if"]
    assert "workflow_dispatch" in candidate["if"]
    assert "inputs.mark13_live_candidate" in candidate["if"]
    assert '"$ORG" == mark13' in candidate["run"]
    assert "deploy-mark13-live-candidate.sh" in candidate["run"]
    assert "rsync" not in candidate["run"] and "bin/deploy.sh" not in candidate["run"]
    assert "payload.json" in candidate["run"] and "tar -C" in candidate["run"]
    assert "SOPS_AGE_KEY='$SOPS_AGE_KEY'" not in candidate["run"]
    assert "'${voice[5]}'" not in candidate["run"]
    assert "sha256sum bin/_pgenv.sh" in candidate["run"]
    assert "sha256sum bin/db-backup.sh" in candidate["run"]
    assert '"allow_migration": os.environ["ALLOW_MIGRATION"]' in candidate["run"]
    assert candidate["timeout-minutes"] == "40"


def test_candidate_script_is_migration_guarded_and_preserves_shared_services():
    source = SCRIPT.read_text()
    assert "service=mark13_core" in source
    assert "db-plan" in source and "db-check" in source
    assert "db-state" in source
    assert "db-backup.sh" in source and "db-upgrade" in source
    assert "allow_migration" in source and "separately authorized migration" in source
    assert "c8c039912f27" in source
    assert "d10448a4e08f" in source and "a1f6c03d82be" in source
    assert "services/mark13_core/update?version=" in source
    assert "other_versions" in source and "shared service state" in source.lower()
    assert "before_settings" in source and "previous immutable image" in source
    assert "core_invariants" in source and "node.labels.landlock==true" in source
    assert "1280 * 1024 * 1024" in source and "768 * 1024 * 1024" in source
    assert "HL_GITHUB_AUTHORS" in source
    assert "mark12_fingerprint" in source
    assert "actual_pgenv_sha" in source and "reviewed main" in source
    assert '"$expected" "$before_settings"' in source
    assert '"$desired_settings" "$before_failure_action"' in source
    assert "embedder.sh" not in source and "secrets.sh" not in source
    assert "docker stack deploy" not in source and "docker service update" not in source


def _payload(path: Path, args: list[str]) -> Path:
    protocol, model, enabled, maximum, daily, authors = args
    path.write_text(
        json.dumps(
            {
                "candidate": NEW,
                "expected": OLD,
                "build_sha": SHA,
                "allow_migration": "false",
                "protocol": protocol,
                "live_model": model,
                "hide_enabled": enabled,
                "max_seconds": maximum,
                "daily_seconds": daily,
                "github_authors": json.loads(authors),
                "audio_recording_enabled": "true",
                "media_upload_origins": MEDIA_ORIGINS,
                "pgenv_sha": "d" * 64,
                "dbbackup_sha": "e" * 64,
                "sops_age_key": "AGE-SECRET-KEY-fixture",
            }
        )
    )
    path.chmod(0o600)
    return path


def test_candidate_script_rejects_a0_or_invalid_identity_before_docker(tmp_path):
    invalid = [
        ["live", "gpt-live-1", "false", "900", "7200", AUTHORS],
        ["live", "gpt-live-1", "true", "900", "7200", '{"Ziyue":"larry-ziyue-yin"}'],
    ]
    for index, args in enumerate(invalid):
        payload = _payload(tmp_path / f"payload-{index}.json", args)
        result = subprocess.run(
            ["bash", str(SCRIPT), str(payload)],
            check=False,
            cwd=ROOT,
            text=True,
            capture_output=True,
            timeout=5,
        )
        assert result.returncode == 2
        assert "docker" not in result.stderr.lower()


def _write_executable(path: Path, source: str) -> None:
    path.write_text(textwrap.dedent(source).lstrip())
    path.chmod(0o700)


def _run_candidate_workflow(tmp_path: Path, recording_enabled: str | None):
    workflow = yaml.load(
        (ROOT / ".github/workflows/deploy.yml").read_text(), Loader=yaml.BaseLoader
    )
    candidate = next(
        step for step in workflow["jobs"]["deploy"]["steps"]
        if step.get("name") == "Deploy guarded MARK13 GPT-Live A1 candidate"
    )
    config_dir = tmp_path / "orgs/mark13"
    config_dir.mkdir(parents=True)
    config = (ROOT / "orgs/mark13/config.toml").read_text()
    replacement = (
        f"HL_REALTIME_AUDIO_RECORDING_ENABLED = {json.dumps(recording_enabled)}"
        if recording_enabled is not None else ""
    )
    (config_dir / "config.toml").write_text(
        config.replace('HL_REALTIME_AUDIO_RECORDING_ENABLED = "true"', replacement)
    )
    for name in ("bin", ".github"):
        (tmp_path / name).symlink_to(ROOT / name, target_is_directory=True)
    fake_bin = tmp_path / "mock-bin"
    fake_bin.mkdir()
    captured = tmp_path / "ssh-input.tar"
    _write_executable(fake_bin / "ssh", '#!/bin/sh\ncat > "$CAPTURED_SSH_INPUT"\n')
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", candidate["run"]],
        check=False,
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "CAPTURED_SSH_INPUT": str(captured),
            "ORG": "mark13",
            "IMAGE_TAG": NEW,
            "EXPECTED_IMAGE": OLD,
            "BUILD_SHA": SHA,
            "ALLOW_MIGRATION": "false",
            "SSH_KEY": "fixture-key",
            "SSH_USER": "fixture",
            "SSH_HOST": "unused.invalid",
            "SOPS_AGE_KEY": "fixture-age-key",
            "GHCR_USER": "fixture",
            "GHCR_TOKEN": "fixture-token",
            "RUNNER_TEMP": str(tmp_path),
        },
        text=True,
        capture_output=True,
        timeout=10,
    )
    return result, captured


@pytest.mark.parametrize("recording_enabled", ["true", "false"])
def test_candidate_workflow_transmits_recording_config(tmp_path, recording_enabled):
    result, captured = _run_candidate_workflow(tmp_path, recording_enabled)
    assert result.returncode == 0, result.stderr
    with tarfile.open(captured) as archive:
        payload_file = archive.extractfile("payload.json")
        assert payload_file is not None
        with payload_file:
            payload = json.load(payload_file)
    assert payload["audio_recording_enabled"] == recording_enabled
    assert payload["media_upload_origins"] == MEDIA_ORIGINS
    assert payload["github_authors"] == {}
    assert payload["allow_migration"] == "false"


@pytest.mark.parametrize("recording_enabled", [None, "", "TRUE", "true\nfalse"])
def test_candidate_workflow_rejects_invalid_recording_before_ssh(tmp_path, recording_enabled):
    result, captured = _run_candidate_workflow(tmp_path, recording_enabled)
    assert result.returncode == 2
    assert not captured.exists()


@pytest.mark.parametrize("recording_enabled", [None, "", "TRUE", "true\n", True, 1, [], {}])
def test_candidate_script_rejects_invalid_recording_before_docker(tmp_path, recording_enabled):
    payload_path = _payload(
        tmp_path / "payload.json", ["live", "gpt-live-1", "true", "900", "7200", AUTHORS]
    )
    payload = json.loads(payload_path.read_text())
    if recording_enabled is None:
        del payload["audio_recording_enabled"]
    else:
        payload["audio_recording_enabled"] = recording_enabled
    payload_path.write_text(json.dumps(payload))
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    marker = tmp_path / "docker-called"
    _write_executable(fake_bin / "docker", '#!/bin/sh\ntouch "$DOCKER_MARKER"\nexit 99\n')
    result = subprocess.run(
        ["bash", str(SCRIPT), str(payload_path)],
        check=False,
        cwd=ROOT,
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "DOCKER_MARKER": str(marker),
        },
        text=True,
        capture_output=True,
        timeout=5,
    )
    assert result.returncode == 2
    assert not marker.exists()


@pytest.mark.parametrize(
    "origins",
    ["[]", "{}", "null", "[42]", '["http://bucket.example"]',
     '["https://user@bucket.example"]', '["https://bucket.example/path"]',
     '["https://bucket.example?query"]', '["https://bucket.example#fragment"]'],
)
def test_candidate_rejects_invalid_media_origins_before_docker(tmp_path, origins):
    payload_path = _payload(
        tmp_path / "payload.json", ["live", "gpt-live-1", "true", "900", "7200", AUTHORS]
    )
    payload = json.loads(payload_path.read_text())
    payload["media_upload_origins"] = origins
    payload_path.write_text(json.dumps(payload))
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    marker = tmp_path / "docker-called"
    _write_executable(fake_bin / "docker", '#!/bin/sh\ntouch "$DOCKER_MARKER"\nexit 99\n')
    result = subprocess.run(
        ["bash", str(SCRIPT), str(payload_path)], check=False,
        env={**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}", "DOCKER_MARKER": str(marker)},
        text=True, capture_output=True, timeout=5,
    )
    assert result.returncode == 2
    assert not marker.exists()


def _run_candidate_with_fake_swarm(
    tmp_path: Path,
    *,
    fail_candidate: bool,
    pending: int = 0,
    allow_migration: bool = False,
    db_applied: str | None = None,
    db_head: str = "a1f6c03d82be",
    failure_action: str = "continue",
    auto_rollback: bool = False,
    post_ready_drift: str | None = None,
    fail_final_health: bool = False,
    action_drift: str | None = None,
    uncertain_initial_update: bool = False,
    uncertain_rollback_updating_reads: int = 0,
    delayed_initial_outcome: str | None = None,
    recording_enabled: str = "true",
    previous_recording: str | None = None,
    previous_origins: str | None = None,
):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    ops_root = tmp_path / "hl-ops"
    (ops_root / "bin").mkdir(parents=True)
    pgenv = ops_root / "bin/_pgenv.sh"
    pgenv.write_text(
        """
hl_pg_env() {
  printf '%s\n' \
    'HL_PG_HOST=pg' 'HL_PG_PORT=5432' 'HL_PG_DBNAME=mark13' 'HL_PG_USER=mark13'
}
hl_pg_password() { printf '%s' 'fixture-password'; }
""".lstrip()
    )
    pgenv_sha = hashlib.sha256(pgenv.read_bytes()).hexdigest()
    old_build_sha = "e" * 40
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "image": OLD,
                "version": 7,
                "env": [
                    "OTHER=preserved",
                    "HL_PG_HOST=pg",
                    "HL_PG_PORT=5432",
                    "HL_PG_DBNAME=mark13",
                    "HL_PG_USER=mark13",
                ] + (
                    [f"HL_REALTIME_AUDIO_RECORDING_ENABLED={previous_recording}"]
                    if previous_recording is not None else []
                ) + (
                    [f"HL_LANGFUSE_MEDIA_UPLOAD_ORIGINS={previous_origins}"]
                    if previous_origins is not None else []
                ),
                "failure_action": failure_action,
                "update_state": "completed",
                "updates": [],
                "candidate": NEW,
                "expected": OLD,
                "candidate_sha": SHA,
                "old_sha": old_build_sha,
                "fail_candidate": fail_candidate,
                "pending": pending,
                "db_applied": db_applied or {
                    0: "a1f6c03d82be",
                    1: "d10448a4e08f",
                    2: "c8c039912f27",
                }.get(pending, "unexpected-revision"),
                "db_head": db_head,
                "backups": [],
                "migrations": [],
                "auto_rollback": auto_rollback,
                "post_ready_drift": post_ready_drift,
                "drift_injected": False,
                "bad_invariants": False,
                "candidate_readyz_calls": 0,
                "fail_final_health": fail_final_health,
                "action_drift": action_drift,
                "action_drift_injected": False,
                "uncertain_initial_update": uncertain_initial_update,
                "updating_reads_remaining": uncertain_rollback_updating_reads,
                "sleep_calls": 0,
                "delayed_initial_outcome": delayed_initial_outcome,
                "pending_initial_spec": None,
                "mark12_image": "ghcr.io/seekmi-technologies/hidden-layer@sha256:" + "f" * 64,
                "mark12_version": 11,
                "mark12_env": ["HL_REALTIME_PROTOCOL=realtime"],
            }
        )
    )
    _write_executable(
        ops_root / "bin/db-backup.sh",
        r'''
        #!/usr/bin/env python3
        import json, os, pathlib, sys
        if sys.argv[1] != "mark13": raise SystemExit(2)
        path = os.environ["FAKE_STATE"]
        state = json.load(open(path))
        dest = pathlib.Path(path).parent / f"mark13-{state['db_applied']}.dump"
        dest.write_text("verified fixture backup")
        state["backups"].append(str(dest))
        json.dump(state, open(path, "w"))
        print(f"backed up mark13: {dest} (1K, head {state['db_applied']})")
        ''',
    )
    dbbackup_sha = hashlib.sha256(
        (ops_root / "bin/db-backup.sh").read_bytes()
    ).hexdigest()
    _write_executable(
        fake_bin / "docker",
        r'''
        #!/usr/bin/env python3
        import json, os, sys
        path = os.environ["FAKE_STATE"]
        state = json.load(open(path))
        args = sys.argv[1:]
        if args[:1] == ["version"]:
            print("1.47")
        elif args[:2] == ["service", "ls"]:
            print("core-id\nmark12-id\nembedder-id\nacme-id")
        elif args[:2] == ["service", "inspect"]:
            fmt = args[args.index("--format") + 1]
            targets = args[args.index("--format") + 2:]
            if fmt == "{{.Spec.TaskTemplate.ContainerSpec.Image}}": print(state["image"])
            elif fmt == "{{.Version.Index}}": print(state["version"])
            elif fmt == "{{.UpdateStatus.State}}":
                print(state["update_state"])
                if state["update_state"] == "updating" and state["updating_reads_remaining"] > 0:
                    state["updating_reads_remaining"] -= 1
                    if state["updating_reads_remaining"] == 0:
                        state["update_state"] = "rollback_started"
                    json.dump(state, open(path, "w"))
                elif state["update_state"] == "rollback_started" and state["auto_rollback"]:
                    state["image"] = state["rollback_image"]
                    state["env"] = state["rollback_env"]
                    state["failure_action"] = (
                        "pause" if state["action_drift"] == "auto_rollback"
                        else state["rollback_failure_action"]
                    )
                    state["version"] += 1
                    state["update_state"] = "rollback_completed"
                    json.dump(state, open(path, "w"))
            elif fmt == "{{json .Spec.TaskTemplate.ContainerSpec.Env}}": print(json.dumps(state["env"]))
            elif fmt == "{{json .Spec.TaskTemplate}}":
                placement = [] if state["bad_invariants"] else ["node.labels.landlock==true"]
                limit = 1 if state["bad_invariants"] else 1280 * 1024 * 1024
                print(json.dumps({
                    "ContainerSpec": {"Image": state["image"], "Env": state["env"]},
                    "Placement": {"Constraints": placement},
                    "Resources": {
                        "Limits": {"MemoryBytes": limit},
                        "Reservations": {"MemoryBytes": 768 * 1024 * 1024},
                    },
                }))
            elif fmt == "{{json .Spec.UpdateConfig}}":
                print(json.dumps({"FailureAction": state["failure_action"]}))
            elif fmt == "{{json .}}":
                if targets == ["mark12_core"]:
                    print(json.dumps({
                        "ID": "mark12-service-id",
                        "Version": {"Index": state["mark12_version"]},
                        "Spec": {
                            "Name": "mark12_core",
                            "TaskTemplate": {"ContainerSpec": {
                                "Image": state["mark12_image"],
                                "Env": state["mark12_env"],
                            }},
                        },
                    }))
                    raise SystemExit
                placement = [] if state["bad_invariants"] else ["node.labels.landlock==true"]
                limit = 1 if state["bad_invariants"] else 1280 * 1024 * 1024
                print(json.dumps({
                    "Version": {"Index": state["version"]},
                    "Spec": {
                        "Name": "mark13_core",
                        "TaskTemplate": {
                            "ContainerSpec": {"Image": state["image"], "Env": state["env"]},
                            "Placement": {"Constraints": placement},
                            "Resources": {
                                "Limits": {"MemoryBytes": limit},
                                "Reservations": {"MemoryBytes": 768 * 1024 * 1024},
                            },
                        },
                        "UpdateConfig": {"FailureAction": state["failure_action"]},
                    },
                }))
            elif fmt == "{{.Spec.Name}} {{.Version.Index}}":
                rows = {
                    "core-id": "mark13_core 7",
                    "mark12-id": f"mark12_core {state['mark12_version']}",
                    "embedder-id": "embedder 8",
                    "acme-id": "acme_core 3",
                }
                print("\n".join(rows[target] for target in targets))
            else: raise SystemExit(f"unexpected inspect format: {fmt}")
        elif args[:2] == ["image", "inspect"]:
            image = args[-1]
            build = state["candidate_sha"] if image == state["candidate"] else state["old_sha"]
            print(json.dumps([f"HL_BUILD_SHA={build}"]))
        elif args[:1] == ["pull"]:
            pass
        elif args[:1] == ["run"]:
            command = args[-1]
            if command == "db-plan": print(f"pending={state['pending']} downtime=0")
            elif command == "db-check": pass
            elif command == "db-state":
                print(
                    f"head={state['db_head']}\npending={state['pending']}\n"
                    f"downtime=0\nahead=\napplied={state['db_applied']}"
                )
            elif command == "db-upgrade":
                if not state["backups"]:
                    raise SystemExit("backup required before migration")
                if (state["db_head"] == "5b105d32509e"
                        and state["db_applied"] == "a1f6c03d82be"
                        and state["pending"] == 1):
                    state["migrations"].append("a1f6c03d82be->5b105d32509e")
                elif state["db_head"] != "a1f6c03d82be":
                    raise SystemExit("unexpected migration state")
                elif state["db_applied"] == "c8c039912f27" and state["pending"] == 2:
                    state["migrations"].extend([
                        "c8c039912f27->d10448a4e08f",
                        "d10448a4e08f->a1f6c03d82be",
                    ])
                elif state["db_applied"] == "d10448a4e08f" and state["pending"] == 1:
                    state["migrations"].append("d10448a4e08f->a1f6c03d82be")
                else:
                    raise SystemExit("unexpected migration state")
                state["db_applied"] = state["db_head"]
                state["pending"] = 0
                json.dump(state, open(path, "w"))
            else: raise SystemExit(f"unexpected container command: {command}")
        else:
            raise SystemExit(f"unexpected docker args: {args}")
        ''',
    )
    _write_executable(
        fake_bin / "curl",
        r'''
        #!/usr/bin/env python3
        import json, os, sys
        path = os.environ["FAKE_STATE"]
        state = json.load(open(path))
        args = sys.argv[1:]
        if "--unix-socket" in args:
            spec = json.load(sys.stdin)
            update_url = args[-1]
            requested_version = int(update_url.split("version=", 1)[1].split("&", 1)[0])
            old_image = state["image"]
            old_env = list(state["env"])
            old_failure_action = state["failure_action"]
            container = spec["TaskTemplate"]["ContainerSpec"]

            if (state["delayed_initial_outcome"]
                    and state["pending_initial_spec"] is None
                    and old_image == state["expected"]
                    and container["Image"] == state["candidate"]):
                state["pending_initial_spec"] = spec
                json.dump(state, open(path, "w"))
                raise SystemExit(28)

            if state["pending_initial_spec"] is not None:
                if state["delayed_initial_outcome"] == "candidate_wins":
                    pending = state["pending_initial_spec"]
                    pending_container = pending["TaskTemplate"]["ContainerSpec"]
                    pending_old_image = state["image"]
                    state["image"] = pending_container["Image"]
                    state["env"] = pending_container["Env"]
                    state["failure_action"] = pending["UpdateConfig"]["FailureAction"]
                    state["version"] += 1
                    state["update_state"] = "completed"
                    state["updates"].append({"from": pending_old_image, "to": state["image"]})
                elif state["delayed_initial_outcome"] != "baseline_wins":
                    raise SystemExit("unknown delayed initial outcome")
                state["pending_initial_spec"] = None
                json.dump(state, open(path, "w"))

            if requested_version != state["version"]:
                raise SystemExit(22)
            old_image = state["image"]
            old_env = list(state["env"])
            old_failure_action = state["failure_action"]
            state["image"] = container["Image"]
            state["env"] = container["Env"]
            state["failure_action"] = spec["UpdateConfig"]["FailureAction"]
            if (state["action_drift"] == "manual_recovery"
                    and state["image"] == state["expected"]):
                state["failure_action"] = "pause"
            state["version"] += 1
            if state["auto_rollback"] and state["image"] == state["candidate"]:
                state["rollback_image"] = old_image
                state["rollback_env"] = old_env
                state["rollback_failure_action"] = old_failure_action
                state["update_state"] = (
                    "updating" if state["updating_reads_remaining"] > 0
                    else "rollback_started"
                )
            else:
                state["update_state"] = "completed"
            state["updates"].append({"from": old_image, "to": state["image"]})
            json.dump(state, open(path, "w"))
            if (state["uncertain_initial_update"]
                    and old_image == state["expected"]
                    and state["image"] == state["candidate"]):
                raise SystemExit(28)
        else:
            url = args[-1]
            if state["fail_candidate"] and state["image"] == state["candidate"]:
                raise SystemExit(22)
            if url.endswith("/version"):
                build = state["candidate_sha"] if state["image"] == state["candidate"] else state["old_sha"]
                print(json.dumps({"build": build}))
                if (state["image"] == state["candidate"]
                        and state["post_ready_drift"]
                        and not state["drift_injected"]):
                    if state["post_ready_drift"] == "settings":
                        state["env"] = [
                            "HL_REALTIME_LIVE_MODEL=drifted"
                            if value.startswith("HL_REALTIME_LIVE_MODEL=") else value
                            for value in state["env"]
                        ]
                    elif state["post_ready_drift"] == "recording":
                        state["env"] = [
                            "HL_REALTIME_AUDIO_RECORDING_ENABLED=false"
                            if value.startswith("HL_REALTIME_AUDIO_RECORDING_ENABLED=") else value
                            for value in state["env"]
                        ]
                    elif state["post_ready_drift"] == "invariants":
                        state["bad_invariants"] = True
                    else:
                        raise SystemExit("unknown post-ready drift")
                    state["drift_injected"] = True
                    json.dump(state, open(path, "w"))
                if (state["image"] == state["candidate"]
                        and state["action_drift"] == "candidate"
                        and not state["action_drift_injected"]):
                    state["failure_action"] = "pause"
                    state["action_drift_injected"] = True
                    json.dump(state, open(path, "w"))
            elif url.endswith("/readyz"):
                if state["image"] == state["candidate"]:
                    state["candidate_readyz_calls"] += 1
                    json.dump(state, open(path, "w"))
                    if state["fail_final_health"] and state["candidate_readyz_calls"] > 1:
                        raise SystemExit(22)
            else:
                raise SystemExit(f"unexpected curl URL: {url}")
        ''',
    )
    _write_executable(
        fake_bin / "sleep",
        r'''
        #!/usr/bin/env python3
        import json, os
        path = os.environ["FAKE_STATE"]
        state = json.load(open(path))
        state["sleep_calls"] += 1
        json.dump(state, open(path, "w"))
        ''',
    )
    _write_executable(fake_bin / "timeout", "#!/usr/bin/env bash\nshift\nexec \"$@\"\n")

    payload_path = tmp_path / "payload.json"
    payload_path.write_text(
        json.dumps(
            {
                "candidate": NEW,
                "expected": OLD,
                "build_sha": SHA,
                "allow_migration": str(allow_migration).lower(),
                "protocol": "live",
                "live_model": "gpt-live-1",
                "hide_enabled": "true",
                "max_seconds": "900",
                "daily_seconds": "7200",
                "github_authors": {"ou_fixture": "larry-ziyue-yin"},
                "audio_recording_enabled": recording_enabled,
                "media_upload_origins": MEDIA_ORIGINS,
                "pgenv_sha": pgenv_sha,
                "dbbackup_sha": dbbackup_sha,
                "sops_age_key": "AGE-SECRET-KEY-fixture",
            }
        )
    )
    payload_path.chmod(0o600)
    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "FAKE_STATE": str(state_path),
        "HL_OPS_ROOT": str(ops_root),
        "HOME": str(tmp_path),
    }
    result = subprocess.run(
        ["bash", str(SCRIPT), str(payload_path)],
        check=False,
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=20,
    )
    return result, json.loads(state_path.read_text())


def test_candidate_script_executes_only_one_core_update_on_success(tmp_path):
    result, state = _run_candidate_with_fake_swarm(tmp_path, fail_candidate=False)
    assert result.returncode == 0, result.stderr
    assert state["image"] == NEW
    assert state["updates"] == [{"from": OLD, "to": NEW}]
    assert state["failure_action"] == "continue"
    assert "OTHER=preserved" in state["env"]
    assert "HL_REALTIME_LIVE_MODEL=gpt-live-1" in state["env"]


@pytest.mark.parametrize("recording_enabled", ["true", "false"])
def test_candidate_script_applies_recording_and_preserves_other_settings(tmp_path, recording_enabled):
    result, state = _run_candidate_with_fake_swarm(
        tmp_path,
        fail_candidate=False,
        recording_enabled=recording_enabled,
        previous_recording="false" if recording_enabled == "true" else "true",
    )
    assert result.returncode == 0, result.stderr
    assert state["updates"] == [{"from": OLD, "to": NEW}]
    assert [
        value for value in state["env"]
        if value.startswith("HL_REALTIME_AUDIO_RECORDING_ENABLED=")
    ] == [f"HL_REALTIME_AUDIO_RECORDING_ENABLED={recording_enabled}"]
    assert "OTHER=preserved" in state["env"]
    assert state["mark12_env"] == ["HL_REALTIME_PROTOCOL=realtime"]
    assert state["mark12_version"] == 11
    assert state["mark12_image"] == IMAGE + "f" * 64


@pytest.mark.parametrize("previous_recording", [None, "false", "true"])
@pytest.mark.parametrize("auto_rollback", [False, True])
def test_candidate_failure_restores_exact_recording_state(tmp_path, previous_recording, auto_rollback):
    result, state = _run_candidate_with_fake_swarm(
        tmp_path,
        fail_candidate=True,
        recording_enabled="false" if previous_recording == "true" else "true",
        previous_recording=previous_recording,
        auto_rollback=auto_rollback,
        failure_action="rollback" if auto_rollback else "continue",
    )
    assert result.returncode == 1
    assert state["image"] == OLD
    assert [
        value for value in state["env"]
        if value.startswith("HL_REALTIME_AUDIO_RECORDING_ENABLED=")
    ] == (
        [] if previous_recording is None
        else [f"HL_REALTIME_AUDIO_RECORDING_ENABLED={previous_recording}"]
    )
    assert "OTHER=preserved" in state["env"]
    assert state["mark12_env"] == ["HL_REALTIME_PROTOCOL=realtime"]
    assert state["mark12_version"] == 11
    assert state["mark12_image"] == IMAGE + "f" * 64
    assert "operator inspection is required" not in result.stderr


def test_recording_drift_fails_verification_and_restores_previous_value(tmp_path):
    result, state = _run_candidate_with_fake_swarm(
        tmp_path,
        fail_candidate=False,
        recording_enabled="true",
        previous_recording="false",
        post_ready_drift="recording",
    )
    assert result.returncode == 1
    assert state["image"] == OLD
    assert "HL_REALTIME_AUDIO_RECORDING_ENABLED=false" in state["env"]
    assert "image or voice settings drifted" in result.stderr
    assert "recovered on its previous immutable image" in result.stderr


def test_candidate_script_restores_old_image_and_settings_on_health_failure(tmp_path):
    result, state = _run_candidate_with_fake_swarm(tmp_path, fail_candidate=True)
    assert result.returncode == 1
    assert state["image"] == OLD
    assert state["updates"] == [
        {"from": OLD, "to": NEW},
        {"from": NEW, "to": OLD},
    ]
    assert state["failure_action"] == "continue"
    assert "OTHER=preserved" in state["env"]
    assert not any(value.startswith("HL_REALTIME_") for value in state["env"])
    assert "recovered on its previous immutable image" in result.stderr


def test_candidate_script_refuses_schema_change_before_any_service_update(tmp_path):
    result, state = _run_candidate_with_fake_swarm(
        tmp_path,
        fail_candidate=False,
        pending=1,
    )
    assert result.returncode == 1
    assert state["image"] == OLD
    assert state["updates"] == []
    assert "separately authorized migration" in result.stderr


def test_candidate_script_backs_up_migrates_and_then_updates_mark13(tmp_path):
    result, state = _run_candidate_with_fake_swarm(
        tmp_path,
        fail_candidate=False,
        pending=2,
        allow_migration=True,
    )
    assert result.returncode == 0, result.stderr
    assert state["backups"] and Path(state["backups"][0]).is_file()
    assert state["migrations"] == [
        "c8c039912f27->d10448a4e08f",
        "d10448a4e08f->a1f6c03d82be",
    ]
    assert state["db_applied"] == "a1f6c03d82be"
    assert state["pending"] == 0
    assert state["image"] == NEW
    assert state["updates"] == [{"from": OLD, "to": NEW}]
    assert "pre-migration backup verified" in result.stdout


def test_candidate_script_rejects_unreviewed_schema_even_when_authorized(tmp_path):
    result, state = _run_candidate_with_fake_swarm(
        tmp_path,
        fail_candidate=False,
        pending=1,
        allow_migration=True,
        db_applied="unexpected-revision",
    )
    assert result.returncode == 1
    assert state["backups"] == []
    assert state["migrations"] == []
    assert state["updates"] == []
    assert "not at the reviewed pre-migration revision" in result.stderr


@pytest.mark.parametrize("allow_migration", [False, True])
def test_audio_migration_requires_explicit_authorization_and_backup(tmp_path, allow_migration):
    result, state = _run_candidate_with_fake_swarm(
        tmp_path, fail_candidate=False, pending=1, allow_migration=allow_migration,
        db_applied="a1f6c03d82be", db_head="5b105d32509e",
    )
    if not allow_migration:
        assert result.returncode == 1
        assert state["backups"] == state["migrations"] == state["updates"] == []
        assert "separately authorized migration" in result.stderr
        return
    assert result.returncode == 0, result.stderr
    assert state["backups"] and Path(state["backups"][0]).is_file()
    assert state["migrations"] == ["a1f6c03d82be->5b105d32509e"]
    assert state["db_applied"] == state["db_head"] == "5b105d32509e"
    assert state["pending"] == 0
    assert state["updates"] == [{"from": OLD, "to": NEW}]
    assert state["mark12_version"] == 11


@pytest.mark.parametrize(
    ("applied", "head", "pending"),
    [
        ("d10448a4e08f", "5b105d32509e", 2),
        ("a1f6c03d82be", "unreviewed-head", 1),
        ("a1f6c03d82be", "5b105d32509e", 2),
    ],
)
def test_audio_migration_rejects_unreviewed_transitions(tmp_path, applied, head, pending):
    result, state = _run_candidate_with_fake_swarm(
        tmp_path, fail_candidate=False, pending=pending, allow_migration=True,
        db_applied=applied, db_head=head,
    )
    assert result.returncode == 1
    assert state["backups"] == state["migrations"] == state["updates"] == []


def test_audio_migration_preserves_schema_when_candidate_rolls_back(tmp_path):
    result, state = _run_candidate_with_fake_swarm(
        tmp_path, fail_candidate=True, pending=1, allow_migration=True,
        db_applied="a1f6c03d82be", db_head="5b105d32509e",
    )
    assert result.returncode == 1
    assert state["db_applied"] == "5b105d32509e"
    assert state["image"] == OLD
    assert state["updates"] == [{"from": OLD, "to": NEW}, {"from": NEW, "to": OLD}]
    assert state["mark12_version"] == 11


@pytest.mark.parametrize("fail_candidate", [False, True])
@pytest.mark.parametrize("previous_origins", [None, '["https://old.example.com"]'])
def test_media_origins_propagate_and_restore_exactly(tmp_path, fail_candidate, previous_origins):
    result, state = _run_candidate_with_fake_swarm(
        tmp_path, fail_candidate=fail_candidate, previous_origins=previous_origins,
    )
    assert result.returncode == int(fail_candidate), result.stderr
    expected = previous_origins if fail_candidate else MEDIA_ORIGINS
    assert [
        value for value in state["env"] if value.startswith("HL_LANGFUSE_MEDIA_UPLOAD_ORIGINS=")
    ] == ([] if expected is None else [f"HL_LANGFUSE_MEDIA_UPLOAD_ORIGINS={expected}"])


@pytest.mark.parametrize("event", ["push", "repository_dispatch", "workflow_dispatch"])
@pytest.mark.parametrize("org", ["mark13", "mark12"])
def test_general_workflow_excludes_mark13_for_every_trigger(tmp_path, event, org):
    workflow = yaml.load(
        (ROOT / ".github/workflows/deploy.yml").read_text(), Loader=yaml.BaseLoader
    )
    target = next(step for step in workflow["jobs"]["deploy"]["steps"] if step.get("id") == "target")
    source = target["run"]
    for key, value in {
        "github.event_name": event,
        "github.event.client_payload.org": org,
        "github.event.client_payload.image_tag": NEW,
        "inputs.org": org,
        "inputs.image_tag": NEW,
        "github.event.before": "before",
        "github.sha": "after",
    }.items():
        source = source.replace("${{ " + key + " }}", value)
    (tmp_path / "orgs" / org).mkdir(parents=True)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    _write_executable(fake_bin / "git", f"#!/bin/sh\nprintf '%s\\n' orgs/{org}/config.toml\n")
    output = tmp_path / "outputs"
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", source], cwd=tmp_path, text=True,
        capture_output=True, timeout=5, check=False,
        env={**os.environ, "GITHUB_OUTPUT": str(output), "PATH": f"{fake_bin}:{os.environ['PATH']}"},
    )
    assert result.returncode == 0, result.stderr
    if org == "mark13":
        assert not output.exists()
        assert "no general deploy" in result.stdout
    else:
        assert f"org={org}" in output.read_text()


def test_candidate_script_waits_for_swarm_automatic_rollback(tmp_path):
    result, state = _run_candidate_with_fake_swarm(
        tmp_path,
        fail_candidate=True,
        failure_action="rollback",
        auto_rollback=True,
    )
    assert result.returncode == 1
    assert state["image"] == OLD
    assert state["updates"] == [{"from": OLD, "to": NEW}]
    assert state["failure_action"] == "rollback"
    assert "automatic rollback restored" in result.stderr


def test_candidate_script_restores_old_candidate_after_settings_drift(tmp_path):
    result, state = _run_candidate_with_fake_swarm(
        tmp_path,
        fail_candidate=False,
        post_ready_drift="settings",
    )
    assert result.returncode == 1
    assert state["image"] == OLD
    assert state["updates"] == [
        {"from": OLD, "to": NEW},
        {"from": NEW, "to": OLD},
    ]
    assert "image or voice settings drifted" in result.stderr
    assert "recovered on its previous immutable image" in result.stderr


def test_candidate_script_removes_candidate_after_invariant_drift(tmp_path):
    result, state = _run_candidate_with_fake_swarm(
        tmp_path,
        fail_candidate=False,
        post_ready_drift="invariants",
    )
    assert result.returncode == 1
    assert state["image"] == OLD
    assert state["updates"] == [
        {"from": OLD, "to": NEW},
        {"from": NEW, "to": OLD},
    ]
    assert "placement or resource envelope drifted" in result.stderr
    assert "operator inspection is required" in result.stderr


def test_candidate_script_restores_old_candidate_after_final_health_failure(tmp_path):
    result, state = _run_candidate_with_fake_swarm(
        tmp_path,
        fail_candidate=False,
        fail_final_health=True,
    )
    assert result.returncode == 1
    assert state["image"] == OLD
    assert state["updates"] == [
        {"from": OLD, "to": NEW},
        {"from": NEW, "to": OLD},
    ]
    assert "final public health verification failed" in result.stderr
    assert "recovered on its previous immutable image" in result.stderr


def test_candidate_script_rejects_failure_action_drift_and_restores_it(tmp_path):
    result, state = _run_candidate_with_fake_swarm(
        tmp_path,
        fail_candidate=False,
        action_drift="candidate",
    )
    assert result.returncode == 1
    assert state["image"] == OLD
    assert state["failure_action"] == "continue"
    assert "failure action drifted" in result.stderr
    assert "recovered on its previous immutable image" in result.stderr


def test_auto_rollback_action_drift_requires_verified_manual_recovery(tmp_path):
    result, state = _run_candidate_with_fake_swarm(
        tmp_path,
        fail_candidate=True,
        failure_action="rollback",
        auto_rollback=True,
        action_drift="auto_rollback",
    )
    assert result.returncode == 1
    assert state["image"] == OLD
    assert state["failure_action"] == "rollback"
    assert state["updates"] == [
        {"from": OLD, "to": NEW},
        {"from": OLD, "to": OLD},
    ]
    assert "automatic rollback restored" not in result.stderr
    assert "recovered on its previous immutable image" in result.stderr


def test_manual_recovery_action_drift_is_not_reported_as_success(tmp_path):
    result, state = _run_candidate_with_fake_swarm(
        tmp_path,
        fail_candidate=True,
        action_drift="manual_recovery",
    )
    assert result.returncode == 1
    assert state["image"] == OLD
    assert state["failure_action"] == "pause"
    assert "operator inspection is required" in result.stderr
    assert "recovered on its previous immutable image" not in result.stderr


@pytest.mark.parametrize("previous_recording", [None, "false"])
def test_uncertain_initial_update_is_read_back_and_candidate_is_removed(tmp_path, previous_recording):
    result, state = _run_candidate_with_fake_swarm(
        tmp_path,
        fail_candidate=False,
        uncertain_initial_update=True,
        previous_recording=previous_recording,
    )
    assert result.returncode == 1
    assert state["image"] == OLD
    assert state["failure_action"] == "continue"
    assert [
        value for value in state["env"]
        if value.startswith("HL_REALTIME_AUDIO_RECORDING_ENABLED=")
    ] == (
        [] if previous_recording is None
        else [f"HL_REALTIME_AUDIO_RECORDING_ENABLED={previous_recording}"]
    )
    assert state["updates"] == [
        {"from": OLD, "to": NEW},
        {"from": NEW, "to": OLD},
    ]
    assert "update acknowledgement is uncertain" in result.stderr
    assert "recovered on its previous immutable image" in result.stderr


def test_delayed_initial_write_is_fenced_when_baseline_cas_wins(tmp_path):
    result, state = _run_candidate_with_fake_swarm(
        tmp_path,
        fail_candidate=False,
        delayed_initial_outcome="baseline_wins",
        previous_recording="false",
    )
    assert result.returncode == 1
    assert state["image"] == OLD
    assert state["version"] > 7
    assert state["pending_initial_spec"] is None
    assert "HL_REALTIME_AUDIO_RECORDING_ENABLED=false" in state["env"]
    assert state["updates"] == [{"from": OLD, "to": OLD}]
    assert "update acknowledgement is uncertain" in result.stderr
    assert "recovered on its previous immutable image" in result.stderr


@pytest.mark.parametrize("previous_recording", [None, "false"])
def test_delayed_initial_write_is_restored_when_candidate_cas_wins(tmp_path, previous_recording):
    result, state = _run_candidate_with_fake_swarm(
        tmp_path,
        fail_candidate=False,
        delayed_initial_outcome="candidate_wins",
        previous_recording=previous_recording,
    )
    assert result.returncode == 1
    assert state["image"] == OLD
    assert state["version"] > 8
    assert state["pending_initial_spec"] is None
    assert [
        value for value in state["env"]
        if value.startswith("HL_REALTIME_AUDIO_RECORDING_ENABLED=")
    ] == (
        [] if previous_recording is None
        else [f"HL_REALTIME_AUDIO_RECORDING_ENABLED={previous_recording}"]
    )
    assert state["updates"] == [
        {"from": OLD, "to": NEW},
        {"from": NEW, "to": OLD},
    ]
    assert "update acknowledgement is uncertain" in result.stderr
    assert "recovered on its previous immutable image" in result.stderr


def test_uncertain_rollback_waits_between_updating_state_reads(tmp_path):
    result, state = _run_candidate_with_fake_swarm(
        tmp_path,
        fail_candidate=False,
        failure_action="rollback",
        auto_rollback=True,
        uncertain_initial_update=True,
        uncertain_rollback_updating_reads=3,
        previous_recording="false",
    )
    assert result.returncode == 1
    assert state["image"] == OLD
    assert state["failure_action"] == "rollback"
    assert "HL_REALTIME_AUDIO_RECORDING_ENABLED=false" in state["env"]
    assert state["updates"] == [{"from": OLD, "to": NEW}]
    assert state["sleep_calls"] >= 4
    assert "automatic rollback restored" in result.stderr


def test_mark13_source_config_does_not_copy_mark12_app_scoped_identity():
    with (ROOT / "orgs/mark13/config.toml").open("rb") as handle:
        env = tomllib.load(handle)["env"]
    authors = json.loads(env["HL_GITHUB_AUTHORS"])
    assert authors == {}
