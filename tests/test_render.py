"""Unit tests for bin/render.py placement + resources — no docker, no network.

Guards the two mechanical causes of the 2026-07-27 fleet OOM (#24): a core must carry the
fleet-wide `node.role==worker` constraint, and it must reserve memory so swarm's scheduler
(which bin-packs on reservations only) can see it.

render.py is a script, not a package module — load it by path.
"""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("hl_render", ROOT / "bin" / "render.py")
render = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(render)


def test_role_only_when_org_has_no_pin():
    assert render._placement("worker", None) == {
        "placement": {"constraints": ["node.role==worker"]}
    }


def test_pin_is_anded_after_the_role():
    # Order matters only for readability/diffs, but swarm ANDs both — a pinned org stays on its
    # box AND is still barred from the manager.
    assert render._placement("worker", "box3") == {
        "placement": {"constraints": ["node.role==worker", "node.hostname==box3"]}
    }


def test_empty_role_drops_the_constraint():
    # Escape hatch for a single-node swarm, where the only node IS the manager: no placement key
    # at all, otherwise nothing could ever schedule.
    assert render._placement("", None) == {}


def test_pin_still_honoured_with_the_policy_off():
    assert render._placement("", "box3") == {
        "placement": {"constraints": ["node.hostname==box3"]}
    }


def test_rendered_core_is_worker_pinned_and_reserves_memory():
    out = subprocess.run(
        [sys.executable, "bin/render.py", "iris", "test:tag"],
        cwd=ROOT, capture_output=True, check=True,
    ).stdout
    deploy = json.loads(out)["services"]["core"]["deploy"]
    assert deploy["placement"]["constraints"] == ["node.role==worker"]
    # Reservation is what the scheduler accounts; the limit stays above measured peaks (~535 MiB).
    assert deploy["resources"]["reservations"]["memory"] == "640M"
    assert deploy["resources"]["limits"]["memory"] == "768M"


def test_mark12_stays_on_worker_with_proven_shared_postgres_path():
    out = subprocess.run(
        [sys.executable, "bin/render.py", "mark12", "test:tag"],
        cwd=ROOT, capture_output=True, check=True,
    ).stdout
    deploy = json.loads(out)["services"]["core"]["deploy"]
    assert deploy["placement"]["constraints"] == [
        "node.role==worker",
        "node.hostname==vmi3484979",
    ]


def test_whatsapp_bearer_is_a_per_org_secret():
    defs, mounts = render._secret_defs("acme")
    assert defs["acme_wa_bridge_token"] == {"external": True}
    assert {"source": "acme_wa_bridge_token", "target": "wa_bridge_token"} in mounts


def test_every_org_inherits_the_fleet_responses_pin():
    """The main-loop model is a FLEET decision, so no org may drift off it silently. It is
    also the image feature's whole on switch ("vision" in the name), which is why the
    assertion is on the substring and not on an exact id: the pin can move to a newer
    vision model without touching this test, but an org that quietly loses vision fails it."""
    for org in sorted(p.name for p in (ROOT / "orgs").iterdir() if p.is_dir()):
        env = render._merge_env(org, "example.com")
        assert "vision" in env["HL_RESPONSES_MODEL"], org
        assert env["HL_RESPONSES_BASE_URL"] == "https://api.deepseek.com", org


def test_an_org_can_roll_the_model_back_without_a_rebuild(monkeypatch):
    """The documented rollback: HL_RESPONSES_MODEL in orgs/<org>/config.toml beats base.toml,
    so one org can drop to the text-only model — which also turns its image download and
    upload off — by config alone."""
    real = render._load_toml

    def fake(path):
        data = real(path)
        if path.name == "config.toml" and path.parent.name == "iris":
            return {**data, "env": {**data.get("env", {}),
                                    "HL_RESPONSES_MODEL": "deepseek-v4-flash"}}
        return data

    monkeypatch.setattr(render, "_load_toml", fake)
    assert render._merge_env("iris", "example.com")["HL_RESPONSES_MODEL"] == (
        "deepseek-v4-flash")
    # ...and its neighbour is untouched by that org's choice.
    assert "vision" in render._merge_env("acme", "example.com")["HL_RESPONSES_MODEL"]
