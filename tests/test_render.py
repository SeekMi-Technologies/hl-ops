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


def test_a_capability_label_narrows_placement_without_naming_a_box():
    """The long-run shape for "this org needs a node that can do X". A hostname pin makes
    the same sentence about a BOX, and quietly becomes wrong the day that box is replaced."""
    assert render._placement("worker", None, ["landlock=true"]) == {
        "placement": {"constraints": ["node.role==worker", "node.labels.landlock==true"]}
    }


def test_a_bare_label_asserts_only_that_it_exists():
    assert render._placement("", None, ["gpu"]) == {
        "placement": {"constraints": ["node.labels.gpu!="]}
    }


def test_labels_compose_with_a_hostname_pin_and_ignore_blanks():
    assert render._placement("worker", "vmi3484979", ["landlock=true", "  "]) == {
        "placement": {
            "constraints": ["node.role==worker", "node.hostname==vmi3484979",
                            "node.labels.landlock==true"],
        }
    }


def test_no_labels_renders_exactly_what_it_did_before():
    """Every org that does not ask for one must produce a byte-identical stack file."""
    assert render._placement("worker", None, ()) == render._placement("worker", None)
    assert render._placement("worker", None, None) == render._placement("worker", None)
