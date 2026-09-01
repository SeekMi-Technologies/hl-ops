"""Unit tests for bin/render.py placement + resources — no docker, no network.

Guards the two mechanical causes of the 2026-07-27 fleet OOM (#24): a core must carry the
fleet-wide `node.role==worker` constraint, and it must reserve memory so swarm's scheduler
(which bin-packs on reservations only) can see it.

render.py is a script, not a package module — load it by path.
"""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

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


def test_the_core_memory_envelope_defaults_to_the_fleet_value():
    """Every org that says nothing keeps 768/640 — the value the whole fleet runs on."""
    assert render._envelope({}, {}) == (768, 640)
    assert (render.CORE_LIMIT_MB, render.CORE_RESERVE_MB) == (768, 640)


def test_the_fleet_can_retune_the_default_for_everyone():
    """Same shape as core_node_role: one number in base.toml [fleet], narrowed per org. Every
    org books ~300 MiB it never touches, so this is the knob to reach for when the fleet is
    tight — not fifteen org files."""
    assert render._envelope({"core_limit_mb": 640, "core_reserve_mb": 512}, {}) == (640, 512)


def test_an_org_overrides_the_fleet_value():
    fleet = {"core_limit_mb": 768, "core_reserve_mb": 640}
    assert render._envelope(fleet, {"core_limit_mb": 1280, "core_reserve_mb": 1024}) == (
        1280, 1024
    )
    # One key alone is enough when it does not raise the limit.
    assert render._envelope(fleet, {"core_reserve_mb": 700}) == (768, 700)


def test_a_reservation_above_the_limit_is_refused():
    """Swarm would book memory the cgroup can never hand out."""
    with pytest.raises(SystemExit) as exc:
        render._envelope({}, {"core_limit_mb": 768, "core_reserve_mb": 1024}, "acme")
    assert "exceeds" in str(exc.value)


def test_raising_the_limit_without_the_reservation_is_refused():
    """The dangerous case, and the silent one. Swarm bin-packs on reservations and NEVER on
    real usage, so an org entitled to 1280 MiB while still advertising 640 gets neighbours
    packed onto its node against a number that understates it by 640 MiB — the node then OOMs
    and takes unrelated orgs with it. That is the mechanism behind #24, and the reason this
    fails closed instead of warning."""
    with pytest.raises(SystemExit) as exc:
        render._envelope({}, {"core_limit_mb": 1280}, "sandbox")
    message = str(exc.value)
    assert "core_reserve_mb" in message and "1280" in message


def test_lowering_the_limit_alone_is_allowed():
    """Only RAISING past the fleet limit needs an explicit reservation — an org that shrinks
    is not overstating itself to the scheduler. The reserve>limit guard still applies."""
    assert render._envelope({}, {"core_limit_mb": 700, "core_reserve_mb": 600}) == (700, 600)


def test_an_org_can_raise_its_envelope_for_code_execution():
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
            "[deploy]",
            "[deploy]\ncore_limit_mb = 1280\ncore_reserve_mb = 1024", 1))
        out = subprocess.run(
            [sys.executable, "bin/render.py", "envelope-test", "test:tag"],
            cwd=ROOT, capture_output=True, check=True,
        ).stdout
        deploy = json.loads(out)["services"]["core"]["deploy"]
        assert deploy["resources"]["limits"]["memory"] == "1280M"
        # The reservation is what the scheduler packs on, so it has to move with the limit.
        assert deploy["resources"]["reservations"]["memory"] == "1024M"
    finally:
        shutil.rmtree(org_dir, ignore_errors=True)


def test_every_live_org_still_renders_its_current_envelope():
    """The blast-radius guard for this whole change: no org in the fleet may have its memory
    envelope moved by making the envelope configurable. None of them set the keys today, so
    every one must still come out at the values it is running on right now.

    Rendered through the real script, once per org dir, so a stray key committed to any
    orgs/*/config.toml fails here rather than at deploy time."""
    for org_dir in sorted((ROOT / "orgs").iterdir()):
        if not (org_dir / "config.toml").exists():
            continue
        out = subprocess.run(
            [sys.executable, "bin/render.py", org_dir.name, "test:tag"],
            cwd=ROOT, capture_output=True, check=True,
        ).stdout
        resources = json.loads(out)["services"]["core"]["deploy"]["resources"]
        assert resources["limits"]["memory"] == "768M", org_dir.name
        assert resources["reservations"]["memory"] == "640M", org_dir.name


# ── rolling contract: healthcheck + update_config + rollback_config ────────────────────
#
# None of this existed before the one-track cutover. The org core carried no healthcheck and
# no update_config, so swarm ran its defaults — stop-first, failure_action=pause, no rollback
# — and a task counted as "running" the moment its process started, whether or not the app
# ever came up. deploy.sh and upgrade_flow both told operators the swarm "keeps the old task",
# which nothing configured.


def _core(org: str = "acme", env: dict[str, str] | None = None) -> dict:
    out = subprocess.run(
        [sys.executable, "bin/render.py", org, "test:tag"],
        cwd=ROOT, capture_output=True, check=True,
        env={**os.environ, **(env or {})},
    ).stdout
    return json.loads(out)["services"]["core"]


def test_core_is_health_gated_on_readyz():
    """/readyz, not /healthz: readiness dials the operational Postgres, while /healthz is
    dependency-free liveness that stays green with every authenticated route blocked. Without
    a healthcheck swarm cannot tell a booted app from a crash-looping one."""
    health = _core()["healthcheck"]
    assert "/readyz" in health["test"][-1]
    assert "/healthz" not in health["test"][-1]
    # A cold core loads the fastembed model before it can answer. Too short a start_period and
    # swarm kills a task that was only still booting.
    assert health["start_period"] == "120s"


def test_core_rolls_start_first_and_rolls_back():
    deploy = _core()["deploy"]
    assert deploy["update_config"]["order"] == "start-first"
    assert deploy["update_config"]["failure_action"] == "rollback"
    # The monitor window must outlast the healthcheck's start_period, or it closes while the
    # new task is still legitimately booting and every deploy "succeeds" unchecked.
    assert deploy["update_config"]["monitor"] == "180s"
    # Rolling back a rollback is a loop.
    assert deploy["rollback_config"]["failure_action"] == "pause"


def _probe_org(name: str, deploy_lines: str):
    """A real org config with extra [deploy] keys — copied from a live one, because render.py
    needs the whole config, not a bare [deploy] table. Same shape as the envelope test above."""
    import shutil

    org_dir = ROOT / "orgs" / name
    shutil.copytree(ROOT / "orgs" / "iris", org_dir, dirs_exist_ok=True)
    cfg = org_dir / "config.toml"
    # iris already has a [deploy] section; append INTO it, or tomllib refuses the duplicate.
    cfg.write_text(cfg.read_text().replace("[deploy]", "[deploy]\n" + deploy_lines, 1))
    return org_dir


def test_an_org_can_trade_start_first_back_for_stop_first():
    """The escape hatch, and why it exists.

    start-first keeps both tasks alive across a roll, so the node must satisfy
    core_reserve_mb TWICE for one org. At the 640 default that is 1280 MiB; `sandbox` reserves
    1024, so a start-first roll of sandbox needs 2048 MiB free on one node. The scheduler packs
    on reservations and never looks at real usage (#24), so on a box already carrying the
    embedder's 700 MiB reservation that does not fit.

    The failure is benign and loud rather than an outage — the new task stays unschedulable,
    the OLD one keeps serving, and the deploy fails on its smoke — but an org on a tight node
    should set [deploy].update_order = "stop-first" and take the gap instead."""
    import shutil

    org_dir = _probe_org("stopfirstprobe", 'update_order = "stop-first"')
    try:
        deploy = _core("stopfirstprobe")["deploy"]
        assert deploy["update_config"]["order"] == "stop-first"
        assert deploy["rollback_config"]["order"] == "stop-first"
        # Still health-gated and still rolls back — only the ordering is traded away.
        assert deploy["update_config"]["failure_action"] == "rollback"
    finally:
        shutil.rmtree(org_dir, ignore_errors=True)


def test_a_schema_breaking_release_turns_rollback_off_and_forces_stop_first():
    """HL_DEPLOY_NO_ROLLBACK — deploy.sh sets it for a release whose migration the OLD
    code cannot survive (a revision declaring requires_downtime; see `hl db-plan`).

    Rolling back such a release is worse than not rolling back: swarm would put the
    PREVIOUS image in front of a schema that has already migrated past it, leaving the org
    in a combination that cannot run at all. Pausing leaves a stopped roll and an intact
    new schema, which an operator can go forward from — or restore the dump deploy.sh took
    before it migrated.

    Per-DEPLOY, not per-org: nothing to set in fourteen config.toml files before the
    rollout and nothing to remember to revert afterwards."""
    deploy = _core("acme", env={"HL_DEPLOY_NO_ROLLBACK": "1"})["deploy"]
    assert deploy["update_config"]["failure_action"] == "pause"
    assert deploy["update_config"]["order"] == "stop-first"
    assert deploy["rollback_config"]["order"] == "stop-first"


def test_an_ordinary_release_still_rolls_back_start_first():
    """The flag is opt-in per deploy: unset must leave today's behaviour untouched, or
    every ordinary deploy silently loses its safety net."""
    deploy = _core("acme")["deploy"]
    assert deploy["update_config"]["failure_action"] == "rollback"
    assert deploy["update_config"]["order"] == "start-first"


def test_a_bad_update_order_fails_at_render_not_at_deploy():
    import shutil

    org_dir = _probe_org("badorderprobe", 'update_order = "sideways"')
    try:
        done = subprocess.run(
            [sys.executable, "bin/render.py", "badorderprobe", "test:tag"],
            cwd=ROOT, capture_output=True, text=True,
        )
        assert done.returncode != 0
        assert "update_order" in done.stderr
    finally:
        shutil.rmtree(org_dir, ignore_errors=True)


def test_the_one_shot_maintenance_job_is_not_health_gated():
    """render_memory_scope renders a one-shot that serves no HTTP and must not be rolled or
    probed — which is why the rolling contract is opt-in rather than baked into _service.

    Rendered through the real script, the way tests/test_render_memory_scope.py does."""
    import os

    env = {**os.environ, "HL_PRESENT_SECRETS": "acme_pg_password,deepseek_api_key"}
    out = subprocess.run(
        [sys.executable, "bin/render_memory_scope.py", "acme", "test:sha", "audit"],
        cwd=ROOT, capture_output=True, check=True, env=env,
    ).stdout
    svc = next(iter(json.loads(out)["services"].values()))
    assert "healthcheck" not in svc
    assert "update_config" not in svc["deploy"]
    assert "rollback_config" not in svc["deploy"]
