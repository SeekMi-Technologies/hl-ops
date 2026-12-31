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

from bot import orggen  # noqa: E402  (stdlib-only module; the template onboarding writes)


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
    # The landlock label is a capacity constraint as much as a CodeAct one: it is carried by
    # the Contabo boxes (8-12 GiB), and a core reservation on one of the ~1.9 GiB Alibaba nodes
    # is a number that lies to the scheduler (the manager, box3 and iZrj90f9 all run work swarm
    # cannot see). base.toml [fleet].core_node_labels.
    assert deploy["placement"]["constraints"] == [
        "node.role==worker",
        "node.labels.landlock==true",
    ]
    # Reservation is what the scheduler accounts (above the fleet's p90 steady state); the
    # limit holds the worst core seen (764 MiB) plus a lark-cli fan-out and a child.
    assert deploy["resources"]["reservations"]["memory"] == "768M"
    assert deploy["resources"]["limits"]["memory"] == "1280M"


def test_mark12_stays_on_worker_with_proven_shared_postgres_path():
    out = subprocess.run(
        [sys.executable, "bin/render.py", "mark12", "test:tag"],
        cwd=ROOT, capture_output=True, check=True,
    ).stdout
    deploy = json.loads(out)["services"]["core"]["deploy"]
    assert deploy["placement"]["constraints"] == [
        "node.role==worker",
        "node.hostname==vmi3484979",
        "node.labels.landlock==true",
    ]


def test_the_fleet_label_policy_narrows_and_an_org_cannot_widen_it():
    """An org's node_labels ADD to the fleet's; they never replace them.

    The fleet list is what keeps a core on a node big enough to honour its own reservation,
    so an org dropping it would hand back the failure it exists to prevent (#24). sandbox
    declares landlock=true itself for CodeAct's kernel boundary — a different claim about the
    same label — and the constraint must still be emitted exactly once.
    """
    fleet = {"core_node_labels": ["landlock=true"]}
    assert render._node_labels(fleet, {}) == ("landlock=true",)
    assert render._node_labels(fleet, {"node_labels": ["landlock=true"]}) == ("landlock=true",)
    assert render._node_labels(fleet, {"node_labels": ["gpu=true"]}) == (
        "landlock=true", "gpu=true",
    )
    assert render._node_labels({}, {"node_labels": ["gpu=true"]}) == ("gpu=true",)

    out = subprocess.run(
        [sys.executable, "bin/render.py", "sandbox", "test:tag"],
        cwd=ROOT, capture_output=True, check=True,
    ).stdout
    constraints = json.loads(out)["services"]["core"]["deploy"]["placement"]["constraints"]
    assert constraints.count("node.labels.landlock==true") == 1, constraints


def test_whatsapp_bearer_is_a_per_org_secret():
    defs, mounts = render._secret_defs("acme")
    assert defs["acme_wa_bridge_token"] == {"external": True}
    assert {"source": "acme_wa_bridge_token", "target": "wa_bridge_token"} in mounts


def test_whatsapp_sidecar_renders_isolated_single_core_service():
    out = subprocess.run(
        [sys.executable, "bin/render.py", "gingersoft", "test:tag"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout
    stack = json.loads(out)
    core_env = stack["services"]["core"]["environment"]
    assert core_env["HL_WA_ENABLED"] == "true"
    assert core_env["HL_WA_BRIDGE_URL"] == "http://whatsapp:8091"
    wa = stack["services"]["whatsapp"]
    assert wa["image"] == "hide-whatsapp:f04e140"
    assert wa["networks"] == ["backend"]
    assert wa["environment"]["HL_WEBHOOK_URL"] == "http://core:8080/webhook/wa"
    assert wa["secrets"] == [{"source": "gingersoft_wa_bridge_token", "target": "wa_bridge_token"}]
    assert wa["deploy"]["placement"]["constraints"] == ["node.hostname==vmi3484979"]
    assert wa["deploy"]["update_config"]["order"] == "stop-first"
    assert stack["volumes"]["wa_data"] == {"name": "gingersoft_wa_data"}


def test_whatsapp_sidecar_is_opt_in_only():
    out = subprocess.run(
        [sys.executable, "bin/render.py", "acme", "test:tag"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout
    stack = json.loads(out)
    assert "whatsapp" not in stack["services"]


def test_shared_exa_key_is_the_fleet_default(monkeypatch):
    monkeypatch.setattr(render, "PRESENT", {"exa_api_key"})
    defs, mounts = render._secret_defs("probe")
    assert defs["exa_api_key"] == {"external": True}
    assert {"source": "exa_api_key", "target": "exa_api_key"} in mounts


def test_org_exa_key_wins_over_the_shared_default(monkeypatch):
    monkeypatch.setattr(render, "PRESENT", {"exa_api_key", "probe_exa_api_key"})
    defs, mounts = render._secret_defs("probe")
    assert "exa_api_key" not in defs
    assert defs["probe_exa_api_key"] == {"external": True}
    assert {"source": "probe_exa_api_key", "target": "exa_api_key"} in mounts


def test_participation_secret_is_optional_and_scoped_to_its_org(monkeypatch):
    monkeypatch.setattr(render, "PRESENT", {"probe_participation_api_key"})
    defs, mounts = render._secret_defs("probe")
    assert defs == {"probe_participation_api_key": {"external": True}}
    assert mounts == [{"source": "probe_participation_api_key", "target": "participation_api_key"}]
    assert render._secret_defs("other") == ({}, [])
    monkeypatch.setattr(render, "PRESENT", set())
    assert render._secret_defs("probe") == ({}, [])


def test_web_live_defaults_on_without_enabling_phone_for_new_or_existing_orgs():
    # Acme explicitly enables phone ingress; an ordinary existing org still
    # inherits the browser-only fleet default.
    for org in ("neworgprobe", "gingersoft"):
        env = render._merge_env(org, "hl.example.test")
        assert env["HL_WEB_LIVE_ENABLED"] == "true"
        assert env["HL_AUTH_ENABLED"] == "true"
        assert env["HL_PUBLIC_URL"] == f"https://{org}.hl.example.test"
        assert env.get("HL_PHONE_LIVE_ENABLED", "false") == "false"
        assert env.get("HL_PHONE_VERIFICATION_ENABLED", "false") == "false"


def test_web_live_org_opt_out_and_public_url_override_are_preserved(monkeypatch):
    real = render._load_toml

    def load(path):
        data = real(path)
        if path.name == "config.toml" and path.parent.name == "neworgprobe":
            return {"env": {"HL_WEB_LIVE_ENABLED": "false", "HL_PUBLIC_URL": "https://console.example.test"}}
        return data

    monkeypatch.setattr(render, "_load_toml", load)
    env = render._merge_env("neworgprobe", "example.test")
    assert env["HL_WEB_LIVE_ENABLED"] == "false"
    assert env["HL_PUBLIC_URL"] == "https://console.example.test"
    assert render._merge_env("acme", "example.test")["HL_WEB_LIVE_ENABLED"] == "true"


def test_legacy_org_voice_provider_secret_is_not_selected(monkeypatch):
    monkeypatch.setattr(render, "PRESENT", {"probe_realtime_api_key"})
    definitions, mounts = render._secret_defs("probe")
    assert definitions == {}
    assert mounts == []
    assert render._secret_defs("other") == ({}, [])


def test_every_org_inherits_the_fleet_responses_pin():
    """The main-loop model is a FLEET decision, so no org may drift off it silently. The
    pin must name a card that can see — vision is a catalog field now (image_transport),
    not a name substring — so the assertion is the exact id, and an org that overrides
    it away from the multimodal card fails."""
    for org in sorted(p.name for p in (ROOT / "orgs").iterdir() if p.is_dir()):
        env = render._merge_env(org, "example.com")
        assert env["HL_RESPONSES_MODEL"] == "deepseek-flash", org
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
    assert render._merge_env("acme", "example.com")["HL_RESPONSES_MODEL"] == "deepseek-flash"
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
    """Every org that says nothing gets 1280/768 — the fleet value since CodeAct went
    fleet-wide (base.toml [fleet] has the measurements). The script's own fallback must equal
    base.toml, or a missing key would quietly shrink every org back to the size that OOM-killed
    acme."""
    assert render._envelope({}, {}) == (1280, 768)
    assert (render.CORE_LIMIT_MB, render.CORE_RESERVE_MB) == (1280, 768)
    import tomllib
    fleet = tomllib.loads((ROOT / "base.toml").read_text())["fleet"]
    assert (fleet["core_limit_mb"], fleet["core_reserve_mb"]) == (
        render.FLEET_LIMIT_MB, render.FLEET_RESERVE_MB)


def test_the_fleet_can_retune_the_default_for_everyone():
    """Same shape as core_node_role: one number in base.toml [fleet], narrowed per org — the
    knob to reach for when the fleet is tight, not fifteen org files."""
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
    real usage, so an org entitled to 1536 MiB while still advertising 768 gets neighbours
    packed onto its node against a number that understates it by 768 MiB — the node then OOMs
    and takes unrelated orgs with it. That is the mechanism behind #24, and the reason this
    fails closed instead of warning."""
    with pytest.raises(SystemExit) as exc:
        render._envelope({}, {"core_limit_mb": 1536}, "sandbox")
    message = str(exc.value)
    assert "core_reserve_mb" in message and "1536" in message


def test_the_fleet_limit_itself_needs_no_org_reservation():
    """An org that restates the fleet limit is not raising anything, so the guard must not
    fire — sandbox's 1280 override is exactly this shape once the fleet default reached 1280."""
    assert render._envelope({}, {"core_limit_mb": 1280}) == (1280, 768)


def test_lowering_the_limit_alone_is_allowed():
    """Only RAISING past the fleet limit needs an explicit reservation — an org that shrinks
    is not overstating itself to the scheduler. The reserve>limit guard still applies."""
    assert render._envelope({}, {"core_limit_mb": 700, "core_reserve_mb": 600}) == (700, 600)


def test_an_org_can_raise_its_envelope_past_the_fleet_default():
    """The fleet default carries a CodeAct org since 1280 (run_python's child is the OOM
    killer's first choice, so a runaway costs the program, not the bot). An org that still
    needs more says BOTH numbers, and both reach the rendered spec.

    Rendered end to end through the real script, like the fleet-default test above."""
    import shutil
    org_dir = _probe_org("envelope-test", "core_limit_mb = 1536\ncore_reserve_mb = 1024")
    try:
        out = subprocess.run(
            [sys.executable, "bin/render.py", "envelope-test", "test:tag"],
            cwd=ROOT, capture_output=True, check=True,
        ).stdout
        deploy = json.loads(out)["services"]["core"]["deploy"]
        assert deploy["resources"]["limits"]["memory"] == "1536M"
        # The reservation is what the scheduler packs on, so it has to move with the limit.
        assert deploy["resources"]["reservations"]["memory"] == "1024M"
    finally:
        shutil.rmtree(org_dir, ignore_errors=True)


# Orgs that declare their own envelope, and what it renders to. Everything else must come out
# at the fleet value. Empty since sandbox dropped its 1280/1024 once run_python's child became
# the OOM killer's first choice; an org that needs an override adds itself here, visibly.
DECLARED_ENVELOPES: dict[str, tuple[str, str]] = {}


def test_every_live_org_renders_the_fleet_envelope_or_its_declared_one():
    """The blast-radius guard: rendered through the real script, once per org dir, so a stray
    key committed to any orgs/*/config.toml fails here rather than at deploy time."""
    for org_dir in sorted((ROOT / "orgs").iterdir()):
        if not (org_dir / "config.toml").exists():
            continue
        out = subprocess.run(
            [sys.executable, "bin/render.py", org_dir.name, "test:tag"],
            cwd=ROOT, capture_output=True, check=True,
        ).stdout
        resources = json.loads(out)["services"]["core"]["deploy"]["resources"]
        limit, reserve = DECLARED_ENVELOPES.get(org_dir.name, ("1280M", "768M"))
        assert resources["limits"]["memory"] == limit, org_dir.name
        assert resources["reservations"]["memory"] == reserve, org_dir.name


# CodeAct is a fleet default (base.toml [env]). Orgs that opt out of a switch, and the value
# they render instead. An org that must not have it declares the exception here.
# Anonymous phone demos deliberately expose no code execution or member tools.
CODEACT_OPT_OUTS: dict[str, dict[str, str]] = {
    org: {flag: "false" for flag in (
        "HL_CODE_EXEC_ENABLED", "HL_CODE_EXEC_DEFAULT_ON", "HL_CODE_EXEC_BRIDGE_ENABLED")}
    for org in ("stevinhk", "stevinus")
}
CODEACT_FLAGS = ("HL_CODE_EXEC_ENABLED", "HL_CODE_EXEC_DEFAULT_ON",
                 "HL_CODE_EXEC_BRIDGE_ENABLED", "HL_CLI_SANDBOX_ENABLED")


def test_every_live_org_renders_codeact_on_or_its_declared_opt_out():
    """`upgrade all` turns CodeAct on BY ITSELF only if every org's rendered env carries all
    four switches: the deployment half alone mounts nothing (the console toggle is an absent
    row, i.e. off), and HL_CODE_EXEC_DEFAULT_ON is what makes the app seed that row. Rendered
    through the real script per org dir, so an org-level override cannot slip in unseen."""
    for org_dir in sorted((ROOT / "orgs").iterdir()):
        if not (org_dir / "config.toml").exists():
            continue
        out = subprocess.run(
            [sys.executable, "bin/render.py", org_dir.name, "test:tag"],
            cwd=ROOT, capture_output=True, check=True,
        ).stdout
        env = json.loads(out)["services"]["core"]["environment"]
        for flag in CODEACT_FLAGS:
            want = CODEACT_OPT_OUTS.get(org_dir.name, {}).get(flag, "true")
            assert env.get(flag) == want, (org_dir.name, flag, env.get(flag))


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
    # A running core is killed only after 90 s of consecutive failures (hl-ops #162).
    assert health["retries"] == 9


def test_monitor_outlasts_the_unhealthy_verdict():
    """swarm calls a new task unhealthy at start_period + retries*interval at the latest. A
    monitor window shorter than that closes first and the deploy "succeeds" unchecked."""
    core = _core("iris")
    health, update = core["healthcheck"], core["deploy"]["update_config"]
    secs = lambda v: int(v.rstrip("s"))  # noqa: E731
    verdict = secs(health["start_period"]) + health["retries"] * secs(health["interval"])
    assert secs(update["monitor"]) > verdict


def test_core_rolls_start_first_and_rolls_back():
    deploy = _core("iris")["deploy"]
    assert deploy["update_config"]["order"] == "start-first"
    assert deploy["update_config"]["failure_action"] == "rollback"
    # The monitor window must outlast the healthcheck's start_period, or it closes while the
    # new task is still legitimately booting and every deploy "succeeds" unchecked.
    assert deploy["update_config"]["monitor"] == "240s"
    # Rolling back a rollback is a loop.
    assert deploy["rollback_config"]["failure_action"] == "pause"


def _probe_org(name: str, deploy_lines: str = ""):
    """A whole org config with extra [deploy] keys, because render.py needs the whole config,
    not a bare [deploy] table.

    Built from the fleet bot's own CONFIG_TEMPLATE — exactly what onboarding writes for a new
    org — rather than copied from a live org dir. These tests used to copy orgs/iris; the fleet
    bot offboarded iris, the copy raised FileNotFoundError, and four tests went red with nothing
    wrong in render.py. Any live org can be offboarded the same way; the template cannot."""
    org_dir = ROOT / "orgs" / name
    org_dir.mkdir(parents=True, exist_ok=True)
    cfg = org_dir / "config.toml"
    text = orggen.CONFIG_TEMPLATE.format(
        org=name, domain="example.com", github_repo="https://github.com/example/repo")
    # The template already has a [deploy] section; append INTO it, or tomllib refuses the
    # duplicate table.
    cfg.write_text(text.replace("[deploy]", "[deploy]\n" + deploy_lines, 1))
    return org_dir


def test_an_org_can_trade_start_first_back_for_stop_first():
    """The escape hatch, and why it exists.

    start-first keeps both tasks alive across a roll, so the node must satisfy
    core_reserve_mb TWICE for one org. At the 768 default that is 1536 MiB; `sandbox` reserves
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
    deploy = _core("iris")["deploy"]
    assert deploy["update_config"]["failure_action"] == "rollback"
    assert deploy["update_config"]["order"] == "start-first"


def test_acme_incident_placement_keeps_the_live_agent_on_its_healthy_worker():
    core = _core("acme")
    deploy = core["deploy"]
    assert deploy["placement"]["constraints"] == [
        "node.role==worker", "node.hostname==vmi3484979", "node.labels.landlock==true",
    ]
    assert deploy["update_config"]["order"] == "stop-first"
    assert deploy["rollback_config"]["order"] == "stop-first"
    assert core["environment"]["HL_LIVE_MODEL"] == "gpt-live-1"
    assert core["environment"]["HL_PHONE_SIP_ENABLED"] == "true"
    assert core["environment"]["HL_PHONE_ASSISTANT_NAME"] == "Stevin"
    assert core["environment"]["HL_REALTIME_VOICE"] == "cedar"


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


def test_ola_runtime_renders_a_persistent_pinned_stop_first_service():
    out = subprocess.run(
        [sys.executable, "bin/render.py", "steve", "test:tag"],
        cwd=ROOT, capture_output=True, check=True,
    ).stdout
    stack = json.loads(out)
    core = stack["services"]["core"]
    assert stack["volumes"] == {"ola_runtime": {"name": "steve_ola_runtime"}}
    assert core["volumes"] == [{"type": "volume", "source": "ola_runtime",
                                "target": "/app/data/ola-runtime"}]
    assert core["environment"]["HL_OLA_API_ENABLED"] == "true"
    assert core["environment"]["HL_OLA_API_ACCEPTING"] == "true"
    assert core["environment"]["HL_OLA_RUNTIME_LOCK_DIR"] == "/app/data/ola-runtime"
    assert core["deploy"]["replicas"] == 1
    assert core["deploy"]["update_config"]["order"] == "stop-first"
    assert core["deploy"]["rollback_config"]["order"] == "stop-first"
    assert "node.hostname==vmi3484979" in core["deploy"]["placement"]["constraints"]


@pytest.mark.parametrize("deployment", [
    {"ola_runtime": True, "update_order": "start-first", "node_hostname": "test-node"},
    {"ola_runtime": True, "update_order": "stop-first"},
    {"ola_runtime": "true", "update_order": "stop-first", "node_hostname": "test-node"},
])
def test_ola_runtime_refuses_unsafe_replacement_configuration(monkeypatch, deployment):
    real = render._load_toml

    def load(path):
        data = real(path)
        if path.name == "config.toml":
            return {**data, "deploy": deployment}
        return data

    monkeypatch.setattr(render, "_load_toml", load)
    monkeypatch.setattr(sys, "argv", ["render.py", "steve", "test:tag"])
    with pytest.raises(SystemExit, match="Ola runtime requires|ola_runtime must be boolean"):
        render.main()


def test_legacy_org_does_not_acquire_ola_runtime_storage():
    out = subprocess.run(
        [sys.executable, "bin/render.py", "iris", "test:tag"],
        cwd=ROOT, capture_output=True, check=True,
    ).stdout
    stack = json.loads(out)
    assert "volumes" not in stack
    assert "volumes" not in stack["services"]["core"]
    assert stack["services"]["core"]["deploy"]["update_config"]["order"] == "start-first"


def test_blob_keys_are_per_org_and_the_bucket_follows_them(monkeypatch):
    """The org's own key pair (its bucket policy admits only that user), and a bucket only
    when the keys exist — never a save tool that fails every call."""
    monkeypatch.setattr(render, "PRESENT", {"acme_blob_access_key", "acme_blob_secret_key"})
    defs, mounts = render._secret_defs("acme")
    assert set(defs) == {"acme_blob_access_key", "acme_blob_secret_key"}
    assert {"source": "acme_blob_secret_key", "target": "blob_secret_key"} in mounts
    assert render._secret_defs("other") == ({}, [])
    assert render._merge_env("acme", "olatech.ai")["HL_BLOB_BUCKET"] == "hl-acme"
    assert "HL_BLOB_BUCKET" not in render._merge_env("other", "olatech.ai")


# --- shared Postgres connection budget (#81) ---------------------------------------------


def _budget_rig(tmp_path, n_orgs, *, fleet="pg_max_connections = 300\npg_reserved_connections = 30\n",
                env='HL_PG_POOL_MAX = "4"\nHL_MEM0_PG_MAX = "3"\n'):
    (tmp_path / "base.toml").write_text(f"[fleet]\n{fleet}\n[env]\n{env}", encoding="utf-8")
    for i in range(n_orgs):
        d = tmp_path / "orgs" / f"org{i}"
        d.mkdir(parents=True)
        (d / "config.toml").write_text("[env]\n", encoding="utf-8")
    return tmp_path


def test_the_fleet_as_committed_fits_the_shared_postgres():
    """The CI half of the guard: a config edit that raises a pool, or a hand-added org,
    fails here before it can take the shared server past max_connections again."""
    assert render.pg_budget(ROOT) is None


def test_the_budget_is_each_core_s_worst_case_summed_plus_the_reserve(tmp_path):
    # 4 app + 3 mem0 + 1 session = 8 per core; 33 x 8 + 30 = 294 fits, 34 x 8 + 30 = 302 does not.
    assert render.pg_budget(_budget_rig(tmp_path, 33)) is None
    assert render.pg_budget(tmp_path, new_orgs=("onemore",)) is not None
    assert "302 > max_connections 300" in render.pg_budget(tmp_path, new_orgs=("onemore",))


def test_an_org_that_raises_its_own_pool_is_counted_at_its_own_size(tmp_path):
    _budget_rig(tmp_path, 33)
    (tmp_path / "orgs" / "org0" / "config.toml").write_text(
        '[env]\nHL_PG_POOL_MAX = "12"\n', encoding="utf-8")
    assert "302 > max_connections 300" in render.pg_budget(tmp_path)


def test_an_unpinned_pool_reads_as_the_expensive_pre_81_default(tmp_path):
    # Deleting the pins must not make the fleet look cheaper: 8 + 5 + 1 = 14 per core.
    _budget_rig(tmp_path, 19, env="")
    assert render.pg_budget(tmp_path) is None          # 19 x 14 + 30 = 296
    assert render.pg_budget(tmp_path, new_orgs=("x",)) is not None


def test_an_over_budget_render_warns_but_still_renders(tmp_path):
    """render.py is also how db-backup / db-survey learn an org's PG wiring; a full budget
    must never stop a backup, so render only warns."""
    out = subprocess.run(
        [sys.executable, "bin/render.py", "acme", "test:tag"], cwd=ROOT,
        capture_output=True, check=True,
    )
    assert json.loads(out.stdout)["services"]["core"]
    assert b"budget exceeded" not in out.stderr


def test_the_pg_compose_and_base_toml_agree_on_max_connections():
    """The compose is what the server actually runs; base.toml is what the guard believes."""
    import re
    import tomllib

    compose = (ROOT / "shared-postgres" / "docker-compose.yml").read_text(encoding="utf-8")
    running = int(re.search(r"\"max_connections=(\d+)\"", compose).group(1))
    fleet = tomllib.loads((ROOT / "base.toml").read_text(encoding="utf-8"))["fleet"]
    assert running == fleet["pg_max_connections"]


def test_every_core_runs_with_mem0_telemetry_off():
    """On, mem0 builds a second pgvector pool per client that never runs a query."""
    out = subprocess.run(
        [sys.executable, "bin/render.py", "acme", "test:tag"], cwd=ROOT,
        capture_output=True, check=True,
    ).stdout
    env = json.loads(out)["services"]["core"]["environment"]
    assert env["MEM0_TELEMETRY"] == "false"
    assert render._pg_core_ceiling(env) == 8


def test_org_on_the_legacy_domain_renders_only_its_own_router():
    # Moving the fleet to per-org domains must not touch an org that has not moved.
    assert render._core_labels("acme", "hl.olatech.ai", "hl.olatech.ai") == {
        "traefik.enable": "true",
        "traefik.http.routers.acme.rule": "Host(`acme.hl.olatech.ai`)",
        "traefik.http.routers.acme.entrypoints": "websecure",
        "traefik.http.routers.acme.tls": "true",
        "traefik.http.services.acme.loadbalancer.server.port": "8080",
    }


def test_moved_org_redirects_its_old_host_but_serves_webhooks_directly():
    labels = render._core_labels("acme", "stevin.app", "hl.olatech.ai")
    assert labels["traefik.http.routers.acme.rule"] == "Host(`acme.stevin.app`)"

    assert labels["traefik.http.routers.acme-legacy.rule"] == "Host(`acme.hl.olatech.ai`)"
    assert labels["traefik.http.routers.acme-legacy.middlewares"] == "acme-legacy"
    middleware = "traefik.http.middlewares.acme-legacy.redirectregex"
    assert labels[f"{middleware}.regex"] == "^https?://acme.hl.olatech.ai/(.*)"
    # `docker stack deploy` turns $$ into the literal ${1} Traefik expects.
    assert labels[f"{middleware}.replacement"] == "https://acme.stevin.app/$${1}"
    assert labels[f"{middleware}.permanent"] == "false"

    hooks = "traefik.http.routers.acme-legacy-hooks"
    assert "Host(`acme.hl.olatech.ai`)" in labels[f"{hooks}.rule"]
    assert "PathPrefix(`/webhook/`)" in labels[f"{hooks}.rule"]
    assert "PathPrefix(`/api/phone/`)" in labels[f"{hooks}.rule"]
    assert f"{hooks}.middlewares" not in labels
    # Traefik's default priority is rule length: the hooks router must outrank the redirect.
    assert len(labels[f"{hooks}.rule"]) > len(labels["traefik.http.routers.acme-legacy.rule"])

    # Several routers share the service, so each must name it.
    for router in ("acme", "acme-legacy", "acme-legacy-hooks"):
        assert labels[f"traefik.http.routers.{router}.service"] == "acme"


def test_a_deployed_domain_override_wins_in_deploy_sh():
    script = (ROOT / "bin" / "deploy.sh").read_text()
    assert '_read_domain "$HERE/orgs/$ORG/config.toml"' in script


def test_without_the_webui_flag_core_keeps_the_whole_host():
    # Turning the sidecar on is per org; every other org's labels must not move.
    assert render._core_labels("acme", "stevin.app") == render._core_labels("acme", "stevin.app", webui=False)
    assert "traefik.http.routers.acme-core.rule" not in render._core_labels("acme", "stevin.app")


def test_webui_takes_the_host_and_core_keeps_its_paths():
    core = render._core_labels("acme", "stevin.app", webui=True)
    webui = render._webui_labels("acme", "stevin.app")

    assert webui["traefik.http.routers.acme.rule"] == "Host(`acme.stevin.app`)"
    assert webui["traefik.http.routers.acme.service"] == "acme-webui"
    assert webui["traefik.http.services.acme-webui.loadbalancer.server.port"] == "8080"
    assert "traefik.http.routers.acme.rule" not in core

    rule = core["traefik.http.routers.acme-core.rule"]
    assert rule.startswith("Host(`acme.stevin.app`) && (")
    for path in ("/api/", "/auth/", "/webhook/", "/static/", "/healthz", "/readyz", "/version",
                 "/mcps/oauth/callback", "/openapi.json", "/live/manifest.webmanifest"):
        assert f"`{path}`" in rule, path
    assert "^/mcps/[^/]+/authorize$$" in rule

    assert core["traefik.http.routers.acme-core.service"] == "acme"
    # Explicit, and above any rule-length default the catch-all router could have.
    priority = int(core["traefik.http.routers.acme-core.priority"])
    assert priority > len(webui["traefik.http.routers.acme.rule"])
    assert priority > len(rule)


def test_every_dollar_in_a_rendered_label_survives_stack_interpolation():
    """`docker stack deploy` treats a lone $ as interpolation and refuses the whole spec
    (sandbox deploy, 2026-11-13: "invalid interpolation format … authorize$"). Every $ in a
    label must arrive doubled; $${1} is the redirect's literal ${1}."""
    for webui in (False, True):
        labels = {**render._core_labels("acme", "stevin.app", "hl.olatech.ai", webui=webui),
                  **render._webui_labels("acme", "stevin.app")}
        for key, value in labels.items():
            assert "$" not in value.replace("$$", ""), (key, value)



def test_webui_on_a_moved_org_keeps_the_legacy_redirect_and_hooks():
    core = render._core_labels("acme", "stevin.app", "hl.olatech.ai", webui=True)
    assert "traefik.http.routers.acme.service" not in core  # the webui service owns that router
    assert core["traefik.http.routers.acme-legacy-hooks.service"] == "acme"
    assert core["traefik.http.routers.acme-legacy.middlewares"] == "acme-legacy"


def _render_with(monkeypatch, deploy=None, fleet=None):
    real = render._load_toml

    def load(path):
        data = real(path)
        if path.name == "config.toml" and deploy is not None:
            return {**data, "deploy": {**data.get("deploy", {}), **deploy}}
        if path.name == "base.toml" and fleet is not None:
            return {**data, "fleet": {**data.get("fleet", {}), **fleet}}
        return data

    monkeypatch.setattr(render, "_load_toml", load)
    monkeypatch.setattr(sys, "argv", ["render.py", "iris", "test:tag"])
    import contextlib, io
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        render.main()
    return json.loads(out.getvalue())


def test_webui_flag_adds_a_static_sidecar(monkeypatch):
    stack = _render_with(monkeypatch, deploy={"webui": True},
                         fleet={"webui_image": "ghcr.io/x/stevin-webui:main-abc1234"})
    webui = stack["services"]["webui"]
    assert webui["image"] == "ghcr.io/x/stevin-webui:main-abc1234"
    assert webui["networks"] == ["traefik"]
    assert "secrets" not in webui and "environment" not in webui
    assert webui["deploy"]["labels"]["traefik.http.routers.iris.service"] == "iris-webui"
    assert "traefik.http.routers.iris-core.rule" in stack["services"]["core"]["deploy"]["labels"]


def test_an_org_may_pin_its_own_webui_image(monkeypatch):
    stack = _render_with(monkeypatch, deploy={"webui": True, "webui_image": "ghcr.io/x/w:org"},
                         fleet={"webui_image": "ghcr.io/x/w:fleet"})
    assert stack["services"]["webui"]["image"] == "ghcr.io/x/w:org"


def test_webui_flag_off_renders_no_sidecar(monkeypatch):
    stack = _render_with(monkeypatch, fleet={"webui": False, "webui_image": "ghcr.io/x/w:fleet"})
    assert "webui" not in stack["services"]


def test_fleet_webui_default_turns_the_sidecar_on(monkeypatch):
    monkeypatch.delenv("HL_WEBUI_CORE_OK", raising=False)
    stack = _render_with(monkeypatch, fleet={"webui": True, "webui_image": "ghcr.io/x/w:fleet"})
    assert stack["services"]["webui"]["image"] == "ghcr.io/x/w:fleet"


def test_an_org_opts_out_of_the_fleet_webui(monkeypatch):
    stack = _render_with(monkeypatch, deploy={"webui": False},
                         fleet={"webui": True, "webui_image": "ghcr.io/x/w:fleet"})
    assert "webui" not in stack["services"]


def test_old_core_gate_suppresses_only_the_defaulted_webui(monkeypatch):
    monkeypatch.setenv("HL_WEBUI_CORE_OK", "0")
    fleet = {"webui": True, "webui_image": "ghcr.io/x/w:fleet"}
    assert "webui" not in _render_with(monkeypatch, fleet=fleet)["services"]
    # An org that turned the webui on itself is never gated.
    assert "webui" in _render_with(monkeypatch, deploy={"webui": True}, fleet=fleet)["services"]


def test_base_toml_ships_a_fleet_webui_image():
    fleet = render._load_toml(render.ROOT / "base.toml")["fleet"]
    assert fleet["webui"] is True
    assert fleet["webui_image"].startswith("ghcr.io/seekmi-technologies/stevin-webui:main-")


@pytest.mark.parametrize("deploy,fleet", [
    ({"webui": "true"}, {"webui_image": "ghcr.io/x/w:fleet"}),
    ({"webui": True}, {"webui_image": ""}),
])
def test_webui_refuses_a_bad_flag_or_a_missing_image(monkeypatch, deploy, fleet):
    with pytest.raises(SystemExit, match="webui"):
        _render_with(monkeypatch, deploy=deploy, fleet=fleet)


def test_managed_slack_follows_the_orgs_resource_key(monkeypatch):
    """Managed Slack keeps bot tokens in the encrypted store: the org's key turns it on,
    and an org without one boots with it off instead of failing closed."""
    monkeypatch.setattr(render, "PRESENT", {"acme_resource_secret_key"})
    defs, mounts = render._secret_defs("acme")
    assert {"source": "acme_resource_secret_key", "target": "resource_secret_key"} in mounts
    env = render._merge_env("acme", "olatech.ai")
    assert env["HL_RESOURCE_SECRET_PROVIDER"] == "deployment"
    assert env["HL_RESOURCE_SECRET_ENCRYPT_IDS"] == '["channel:managed:slack"]'
    assert env.get("HL_SLACK_MANAGED_INSTALL_ENABLED") != "false"
    other = render._merge_env("other", "olatech.ai")
    assert other["HL_SLACK_MANAGED_INSTALL_ENABLED"] == "false"
    assert "HL_RESOURCE_SECRET_PROVIDER" not in other


def _github_cfg(monkeypatch, flag):
    real = render._load_toml

    def load(path):
        data = real(path)
        if path.name == "config.toml" and flag is not None:
            return {**data, "deploy": {**data.get("deploy", {}), "github_app": flag}}
        return data

    monkeypatch.setattr(render, "_load_toml", load)


GITHUB_SECRETS = {"github_client_secret", "github_app_webhook_secret", "github_app_private_key"}


def test_github_app_mounts_only_on_opted_in_orgs(monkeypatch):
    """The App's secrets reach a core only with [deploy].github_app; its encrypt id joins
    Slack's only then, because cores before #1148 accept exactly the Slack id."""
    monkeypatch.setattr(render, "PRESENT", {"acme_resource_secret_key", *GITHUB_SECRETS})
    _github_cfg(monkeypatch, True)
    _defs, mounts = render._secret_defs("acme")
    assert GITHUB_SECRETS <= {m["target"] for m in mounts}
    env = render._merge_env("acme", "olatech.ai")
    assert env["HL_RESOURCE_SECRET_ENCRYPT_IDS"] == '["channel:managed:slack", "mcp:integration:github"]'
    assert env["HL_GITHUB_APP_SLUG"] == "stevin-github-integration"


def test_github_app_off_keeps_the_slack_only_store(monkeypatch):
    monkeypatch.setattr(render, "PRESENT", {"acme_resource_secret_key", *GITHUB_SECRETS})
    _github_cfg(monkeypatch, None)
    _defs, mounts = render._secret_defs("acme")
    assert not GITHUB_SECRETS & {m["target"] for m in mounts}
    env = render._merge_env("acme", "olatech.ai")
    assert env["HL_RESOURCE_SECRET_ENCRYPT_IDS"] == '["channel:managed:slack"]'


@pytest.mark.parametrize("flag,present,match", [
    (True, set(GITHUB_SECRETS), "resource_secret_key"),
    ("yes", {"acme_resource_secret_key"}, "true or false"),
])
def test_github_app_refuses_a_bad_flag_or_a_missing_resource_key(monkeypatch, flag, present, match):
    monkeypatch.setattr(render, "PRESENT", present)
    _github_cfg(monkeypatch, flag)
    with pytest.raises(SystemExit, match=match):
        render._secret_defs("acme")


def test_entry_shim_exports_the_github_app_secrets():
    shim = (ROOT / "bin" / "hl-entry.sh").read_text()
    for name, var in (("github_client_secret", "HL_GITHUB_CLIENT_SECRET"),
                      ("github_app_webhook_secret", "HL_GITHUB_APP_WEBHOOK_SECRET"),
                      ("github_app_private_key", "HL_GITHUB_APP_PRIVATE_KEY")):
        assert f"{name}:{var}" in shim


@pytest.mark.parametrize("present", [set(), {"github_client_secret"}])
def test_github_app_refuses_missing_shared_credentials(monkeypatch, present):
    """Opt-in with absent or partial shared credentials would deploy a dead integration."""
    monkeypatch.setattr(render, "PRESENT", {"acme_resource_secret_key", *present})
    _github_cfg(monkeypatch, True)
    with pytest.raises(SystemExit, match="github_app_private_key"):
        render._secret_defs("acme")
    # Narrow maintenance renders and env merging are unaffected.
    render._secret_defs("acme", only_targets={"pg_password"})
    env = render._merge_env("acme", "olatech.ai")
    assert "mcp:integration:github" in env["HL_RESOURCE_SECRET_ENCRYPT_IDS"]


def _github_edge_cfg(monkeypatch, app, edge):
    real = render._load_toml

    def load(path):
        data = real(path)
        if path.name == "config.toml":
            return {**data, "deploy": {**data.get("deploy", {}), "github_app": app, "github_edge": edge}}
        return data

    monkeypatch.setattr(render, "_load_toml", load)


EDGE_TOKEN = "acme_github_edge_register_token"


def test_github_edge_token_mounts_only_with_the_flag(monkeypatch):
    """The token flips a core to edge-only webhooks, so its mere existence must not."""
    monkeypatch.setattr(render, "PRESENT", {"acme_resource_secret_key", EDGE_TOKEN, *GITHUB_SECRETS})
    _github_edge_cfg(monkeypatch, True, False)
    _defs, mounts = render._secret_defs("acme")
    assert "github_edge_register_token" not in {m["target"] for m in mounts}
    _github_edge_cfg(monkeypatch, True, True)
    defs, mounts = render._secret_defs("acme")
    assert {"source": EDGE_TOKEN, "target": "github_edge_register_token"} in mounts
    assert EDGE_TOKEN in defs
    # Narrow maintenance renders never carry it.
    _defs, mounts = render._secret_defs("acme", only_targets={"github_edge_register_token"})
    assert not mounts


@pytest.mark.parametrize("app,edge,present,match", [
    (False, True, {EDGE_TOKEN}, "github_app = true"),
    (True, "yes", {EDGE_TOKEN}, "true or false"),
    (True, True, set(), EDGE_TOKEN),
])
def test_github_edge_refuses_bad_setups(monkeypatch, app, edge, present, match):
    monkeypatch.setattr(render, "PRESENT", {"acme_resource_secret_key", *GITHUB_SECRETS, *present})
    _github_edge_cfg(monkeypatch, app, edge)
    with pytest.raises(SystemExit, match=match):
        render._secret_defs("acme")


def test_entry_shim_exports_the_github_edge_token():
    shim = (ROOT / "bin" / "hl-entry.sh").read_text()
    assert "github_edge_register_token:HL_GITHUB_EDGE_REGISTER_TOKEN" in shim


def test_edge_stack_reads_the_github_secrets_and_app_id():
    import yaml
    stack = yaml.safe_load((ROOT / "edge" / "stack.yml").read_text())
    edge = stack["services"]["edge"]
    assert {"github_app_webhook_secret", "github_edge_register_master_key"} <= set(edge["secrets"])
    assert render.EDGE_SHARED_SECRETS <= set(stack["secrets"])
    base = render._load_toml(ROOT / "base.toml")["env"]
    assert edge["environment"]["HLEDGE_GITHUB_APP_ID"] == base["HL_GITHUB_APP_ID"]


def test_github_app_slots_are_rotatable():
    import yaml
    wf = yaml.load((ROOT / ".github/workflows/rotate-shared-secret.yml").read_text(),
                   Loader=yaml.BaseLoader)
    options = set(wf["on"]["workflow_dispatch"]["inputs"]["key"]["options"])
    assert render.GITHUB_APP_SECRETS <= options
