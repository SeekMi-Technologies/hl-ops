"""Recording operations preserve deployment identity and unrelated service settings."""
import copy
import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/voice-recording.py"
spec = importlib.util.spec_from_file_location("voice_recording", SCRIPT)
voice = importlib.util.module_from_spec(spec)
spec.loader.exec_module(voice)


@pytest.mark.parametrize("env", [[], [voice.FLAG + "=false"], [voice.FLAG + "=true"]])
def test_config_roll_preserves_every_other_service_property(env):
    original = {"Name": "example_core", "Labels": {"purpose": "fixture"},
                "Mode": {"Replicated": {"Replicas": 1}},
                "TaskTemplate": {"Placement": {"Constraints": ["node.role==worker"]},
                                 "ContainerSpec": {"Image": "repository:tag@sha256:" + "a" * 64,
                                                   "Env": ["HL_WEB_LIVE_ENABLED=false", *env],
                                                   "Secrets": [{"SecretID": "fixture"}]}}}
    before = copy.deepcopy(original)
    target = voice.candidate_spec(original)
    assert original == before
    assert voice.environment(target)[voice.FLAG] == "true"
    for config in (target, before):
        container = config["TaskTemplate"]["ContainerSpec"]
        container["Env"] = [e for e in container["Env"] if not e.startswith(voice.FLAG + "=")]
    assert target == before


def test_duplicate_recording_settings_fail_closed():
    with pytest.raises(RuntimeError, match="Duplicate"):
        voice.candidate_spec({"TaskTemplate": {"ContainerSpec": {"Env": [voice.FLAG + "=true", voice.FLAG + "=false"]}}})


@pytest.mark.parametrize(("state", "recording", "same_image", "expected"), [
    ("running", "true", True, True), ("starting", "true", True, False),
    ("running", "false", True, False), ("running", "true", False, False),
])
def test_audit_requires_actual_running_task_image_and_flag(monkeypatch, state, recording, same_image, expected):
    image = "repository@sha256:" + "a" * 64
    service = {"Spec": {"Name": "fixture_core", "Mode": {"Replicated": {"Replicas": 1}},
                        "TaskTemplate": {"ContainerSpec": {"Image": image, "Env": [voice.FLAG + "=true"]}}}}
    task = {"Status": {"State": state}, "Spec": {"ContainerSpec": {
        "Image": image if same_image else "previous-image", "Env": [voice.FLAG + "=" + recording]}}}
    monkeypatch.setattr(voice, "inspect", lambda _: service)
    monkeypatch.setattr(voice, "tasks", lambda _: [task])
    monkeypatch.setattr(voice, "readiness", lambda _: True)
    assert voice.snapshot("fixture_core")["converged"] is expected


def test_config_redeploy_never_strips_an_immutable_image():
    workflow = (SCRIPT.parents[1] / "workflows/deploy.yml").read_text()
    assert "IMAGE_TAG%%@" not in workflow


@pytest.mark.parametrize("org", ["stevinhk", "stevinus"])
def test_public_recording_cannot_enable_an_old_image_after_a_migration(tmp_path, org):
    (tmp_path / "orgs" / org).mkdir(parents=True)
    (tmp_path / "orgs" / org / "config.toml").touch()
    with pytest.raises(RuntimeError, match="compatible image"):
        voice.enable(None, tmp_path, org, "ghcr.io/seekmi-technologies/hidden-layer@sha256:" + "a" * 64, "", "")
