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


def test_the_core_memory_envelope_defaults_to_the_fleet_value(monkeypatch):
    """Every org that says nothing keeps 768/640 — the value the whole fleet runs on."""
    assert render.CORE_LIMIT_MB == 768
    assert render.CORE_RESERVE_MB == 640


def test_an_org_can_raise_its_envelope_for_code_execution(tmp_path):
    """A CodeAct org needs more than 768, and the reason is address space rather than
    memory: [code_exec] mem_mb is RLIMIT_AS, which caps what a child may RESERVE. A chart
    peaks at 70 MiB RSS but needs a 512 MiB AS limit (matplotlib and numpy reserve far
    more than they touch). A program can still touch its whole limit, so the core's cap
    has to clear core + mem_mb or the cgroup OOM killer takes the org's bot down with it:

        340 (core) + 512 (child) = 852  ->  a 768M org cannot host it

    Rendered end to end through the real script, like the fleet-default test above."""
    import shutil
    org_dir = ROOT / "orgs" / "envelope-test"
    shutil.copytree(ROOT / "orgs" / "iris", org_dir, dirs_exist_ok=True)
    try:
        cfg = org_dir / "config.toml"
        # iris already has a [deploy] section; append INTO it, or tomllib refuses the
        # duplicate table.
        cfg.write_text(cfg.read_text().replace(
            "[deploy]", "[deploy]\ncore_limit_mb = 1024", 1))
        out = subprocess.run(
            [sys.executable, "bin/render.py", "envelope-test", "test:tag"],
            cwd=ROOT, capture_output=True, check=True,
        ).stdout
        deploy = json.loads(out)["services"]["core"]["deploy"]
        assert deploy["resources"]["limits"]["memory"] == "1024M"
        # The reservation is what the scheduler packs on, and it did NOT move.
        assert deploy["resources"]["reservations"]["memory"] == "640M"
    finally:
        shutil.rmtree(org_dir, ignore_errors=True)
