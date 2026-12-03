"""webui-org-release: what a dispatch must prove before one org's webui is pinned and rolled.

.github/scripts/webui-org-release.py holds the checks and the config edit;
bin/webui-org-rollout.sh is the manager half. A refused release changes nothing, and a
missing org never means "the fleet".
"""
import importlib.util
import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "webui_org_release", ROOT / ".github" / "scripts" / "webui-org-release.py")
rel = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rel)

SHA = "0123456789abcdef0123456789abcdef01234567"
DIGEST = "sha256:" + "ab" * 32
IMAGE = f"ghcr.io/seekmi-technologies/stevin-webui:org-sandbox-0123456@{DIGEST}"
SENDERS = ["releasebot"]


def payload(**over):
    return {"org": "sandbox", "ref": "refs/heads/org/sandbox", "sha": SHA,
            "digest": DIGEST, "run_id": "42", **over}


@pytest.fixture
def root(tmp_path):
    (tmp_path / "base.toml").write_text(
        '[fleet]\ndomain = "example.test"\nwebui = true\nwebui_image = "ghcr.io/x/webui:main-1"\n',
        encoding="utf-8")
    for org, cfg in {
        "sandbox": '[env]\nA = "1"\n\n[deploy]\n# on\nwebui = true\ndomain = "stevin.test"\n',
        "acme": "[env]\n",
        "optout": "[deploy]\nwebui = false\n",
    }.items():
        (tmp_path / "orgs" / org).mkdir(parents=True)
        (tmp_path / "orgs" / org / "config.toml").write_text(cfg, encoding="utf-8")
    return tmp_path


def test_a_valid_dispatch_resolves_to_one_org_and_a_digest_pinned_image(root):
    out = rel.validate(payload(), "releasebot", SENDERS, root)
    assert out["org"] == "sandbox"
    assert out["tag"] == "ghcr.io/seekmi-technologies/stevin-webui:org-sandbox-0123456"
    assert out["image"] == IMAGE


def test_an_org_on_the_fleet_default_sidecar_is_accepted(root):
    out = rel.validate(payload(org="acme", ref="refs/heads/org/acme"), "releasebot", SENDERS, root)
    assert out["org"] == "acme"


@pytest.mark.parametrize("change, why", [
    ({"org": ""}, "bad or missing org"),
    ({"org": "sandbox acme"}, "bad or missing org"),
    ({"org": "../sandbox"}, "bad or missing org"),
    ({"org": "ghost", "ref": "refs/heads/org/ghost"}, "not configured"),
    ({"org": "optout", "ref": "refs/heads/org/optout"}, "does not run the webui sidecar"),
    ({"ref": "refs/heads/main"}, "is not refs/heads/org/sandbox"),
    ({"ref": "refs/heads/org/acme"}, "is not refs/heads/org/sandbox"),
    ({"ref": "refs/tags/org/sandbox"}, "is not refs/heads/org/sandbox"),
    ({"sha": SHA[:7]}, "not a full commit SHA"),
    ({"digest": "main-0123456"}, "is not sha256"),
    ({"run_id": "42; rm -rf /"}, "bad run id"),
    ({"run_id": 42}, "must be strings"),
    ({"image": "ghcr.io/evil/webui:latest"}, "exactly"),
])
def test_a_bad_payload_is_refused(root, change, why):
    with pytest.raises(rel.Refused, match=why):
        rel.validate(payload(**change), "releasebot", SENDERS, root)


def test_a_payload_without_an_org_is_refused_not_read_as_the_fleet(root):
    body = payload()
    del body["org"]
    with pytest.raises(rel.Refused, match="exactly"):
        rel.validate(body, "releasebot", SENDERS, root)
    with pytest.raises(rel.Refused, match="not an object"):
        rel.validate(None, "releasebot", SENDERS, root)


def test_an_unknown_sender_is_refused(root):
    with pytest.raises(rel.Refused, match="may not release"):
        rel.validate(payload(), "someone", SENDERS, root)
    with pytest.raises(rel.Refused, match="no allowed senders"):
        rel.validate(payload(), "someone", [], root)


def run_json(**over):
    return {"repository": {"full_name": "SeekMi-Technologies/stevin-webui"},
            "path": ".github/workflows/image.yml", "event": "push",
            "head_branch": "org/sandbox", "head_sha": SHA,
            "status": "in_progress", "conclusion": None, **over}


def branch_json(sha=SHA):
    return {"name": "org/sandbox", "commit": {"sha": sha}}


def test_the_run_that_dispatched_is_accepted_while_running_and_on_a_rerun():
    assert rel.source(run_json(), branch_json(), "sandbox", SHA) is False
    done = run_json(status="completed", conclusion="success")
    assert rel.source(done, branch_json(), "sandbox", SHA) is False


@pytest.mark.parametrize("change", [
    {"repository": {"full_name": "SeekMi-Technologies/other"}},
    {"path": ".github/workflows/evil.yml"},
    {"event": "pull_request"},
    {"event": "workflow_dispatch"},
    {"head_branch": "main"},
    {"head_branch": "org/acme"},
    {"head_sha": "f" * 40},
    {"status": "completed", "conclusion": "failure"},
])
def test_a_run_that_is_not_the_claimed_build_is_refused(change):
    with pytest.raises(rel.Refused, match="source run"):
        rel.source(run_json(**change), branch_json(), "sandbox", SHA)


def test_a_sha_that_is_no_longer_the_branch_head_is_superseded():
    assert rel.source(run_json(), branch_json("f" * 40), "sandbox", SHA) is True


def test_a_cancelled_run_a_newer_push_replaced_is_superseded_not_refused():
    cancelled = run_json(status="completed", conclusion="cancelled")
    assert rel.source(cancelled, branch_json("f" * 40), "sandbox", SHA) is True
    with pytest.raises(rel.Refused, match="not a passing build"):
        rel.source(cancelled, branch_json(), "sandbox", SHA)


def test_an_unreadable_branch_is_refused():
    with pytest.raises(rel.Refused):
        rel.source(run_json(), {"message": "Not Found"}, "sandbox", SHA)


def test_pin_adds_only_the_orgs_webui_image_and_never_touches_base_toml(root):
    base = (root / "base.toml").read_text(encoding="utf-8")
    cfg = root / "orgs" / "sandbox" / "config.toml"
    before = tomllib.loads(cfg.read_text(encoding="utf-8"))
    assert rel.pin(root, "sandbox", IMAGE) is True
    text = cfg.read_text(encoding="utf-8")
    after = tomllib.loads(text)
    assert after["deploy"].pop("webui_image") == IMAGE
    assert after == before
    assert "# on\n" in text
    assert (root / "base.toml").read_text(encoding="utf-8") == base
    assert (root / "orgs" / "acme" / "config.toml").read_text(encoding="utf-8") == "[env]\n"


def test_pin_replaces_an_earlier_pin_and_is_a_no_op_when_current(root):
    older = IMAGE.replace("0123456@", "7654321@")
    rel.pin(root, "sandbox", older)
    assert rel.pin(root, "sandbox", IMAGE) is True
    text = (root / "orgs" / "sandbox" / "config.toml").read_text(encoding="utf-8")
    assert text.count("webui_image") == 1 and IMAGE in text
    assert rel.pin(root, "sandbox", IMAGE) is False


def test_pin_creates_the_deploy_table_when_the_org_has_none(root):
    image = IMAGE.replace("org-sandbox-", "org-acme-")
    rel.pin(root, "acme", image)
    cfg = tomllib.loads((root / "orgs" / "acme" / "config.toml").read_text(encoding="utf-8"))
    assert cfg == {"env": {}, "deploy": {"webui_image": image}}


@pytest.mark.parametrize("image", [
    "ghcr.io/seekmi-technologies/stevin-webui:org-sandbox-0123456",       # no digest
    f"ghcr.io/seekmi-technologies/stevin-webui:main-0123456@{DIGEST}",    # the fleet's tag
    f"ghcr.io/seekmi-technologies/stevin-webui:org-acme-0123456@{DIGEST}",  # another org's
    f"ghcr.io/evil/stevin-webui:org-sandbox-0123456@{DIGEST}",
])
def test_pin_refuses_an_image_that_is_not_this_orgs_digest(root, image):
    with pytest.raises(rel.Refused):
        rel.pin(root, "sandbox", image)


# --- bin/webui-org-rollout.sh ---------------------------------------------------------------

def _exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def rig(root, tmp_path_factory):
    work = tmp_path_factory.mktemp("rig")
    (root / "bin").mkdir()
    for name in ("webui-org-rollout.sh", "webui-rollout.sh", "_webui.sh"):
        shutil.copy(ROOT / "bin" / name, root / "bin" / name)
    _exe(root / "bin" / "deploy.sh", '#!/usr/bin/env bash\necho "deploy.sh $*" >> "$CALLS"\n')
    calls = work / "calls.log"
    calls.write_text("", encoding="utf-8")
    state = work / "swarm"
    state.mkdir()
    bindir = work / "fakebin"
    bindir.mkdir()
    _exe(bindir / "sleep", "#!/usr/bin/env bash\nexit 0\n")
    _exe(bindir / "curl", '''#!/usr/bin/env bash
echo "curl $*" >> "$CALLS"
[[ -n "${FAKE_UNHEALTHY:-}" ]] && exit 22
[[ -n "${FAKE_BAD_IMAGE:-}" ]] && grep -qxF "$FAKE_BAD_IMAGE" "$SWARM"/*_webui && exit 22
exit 0
''')
    _exe(bindir / "docker", '''#!/usr/bin/env bash
echo "docker $*" >> "$CALLS"
svc=""; for a in "$@"; do [[ "$a" == *_core || "$a" == *_webui ]] && svc="$a"; done
f="$SWARM/$svc"
case "$1 $2" in
  "service inspect")
    [[ -f "$f" ]] || exit 1
    if [[ "$*" == *UpdateStatus* ]]; then echo "$(cat "$f")|$(cat "$f.status" 2>/dev/null)"
    else cat "$f"; fi ;;
  "service update")
    echo "held=${HL_FLEET_LOCK_HELD:-}" >> "$CALLS"
    if [[ -n "${FAKE_ROLLBACK:-}" ]]; then echo rollback_completed > "$f.status"
    else
      while (( $# )); do [[ "$1" == --image ]] && { echo "$2" > "$f"; }; shift; done
      echo completed > "$f.status"
    fi ;;
  "service ps")
    [[ "$*" == *desired-state=running* && -z "${FAKE_NO_TASK:-}" ]] && echo "Running 2 hours ago" ;;
esac
exit 0
''')

    def run(script, *args, **env):
        done = subprocess.run(
            ["bash", str(root / "bin" / script), *args], cwd=root, capture_output=True, text=True,
            env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "CALLS": str(calls),
                 "SWARM": str(state), "HL_FLEET_LOCK_DIR": str(work),
                 **{k: str(v) for k, v in env.items()}}, timeout=120)
        return done, calls.read_text(encoding="utf-8")

    def service(name, image):
        (state / name).write_text(image, encoding="utf-8")

    run.service = service
    run.state = state
    run.root = root
    return run


OLD = "ghcr.io/x/webui:main-0@sha256:old"


def test_only_that_orgs_webui_service_is_updated(rig):
    for org in ("sandbox", "acme"):
        rig.service(f"{org}_core", "ghcr.io/x/hl:main-1")
        rig.service(f"{org}_webui", OLD)
    rel.pin(rig.root, "sandbox", IMAGE)
    done, log = rig("webui-org-rollout.sh", "sandbox", IMAGE)
    assert done.returncode == 0, done.stderr
    assert f"--image {IMAGE} sandbox_webui" in log
    assert "held=1" in log
    assert "https://sandbox.stevin.test/__webui/health" in log
    assert "DEPLOYED: sandbox" in done.stdout
    assert "deploy.sh" not in log
    assert "acme" not in log
    assert log.count("docker service update") == 1
    assert (rig.state / "acme_webui").read_text(encoding="utf-8") == OLD
    assert (rig.state / "sandbox_core").read_text(encoding="utf-8") == "ghcr.io/x/hl:main-1"


@pytest.mark.parametrize("org, services, env, why", [
    ("ghost", (), {}, "not configured"),
    ("optout", ("optout_core", "optout_webui"), {}, "opted out"),
    ("sandbox", (), {}, "not provisioned"),
    ("sandbox", ("sandbox_core",), {}, "does not provision one"),
    ("sandbox", ("sandbox_core", "sandbox_webui"), {"FAKE_NO_TASK": 1}, "no running task"),
    ("", (), {}, "bad org"),
])
def test_an_org_that_cannot_take_a_release_is_refused_untouched(rig, org, services, env, why):
    for name in services:
        rig.service(name, OLD)
    for args in (("--check", org), (org, IMAGE)):
        done, log = rig("webui-org-rollout.sh", *args, **env)
        assert done.returncode != 0
        assert "NOT DEPLOYED" in done.stderr and why in done.stderr
        assert "service update" not in log and "deploy.sh" not in log


def test_check_passes_for_a_running_sidecar_and_changes_nothing(rig):
    rig.service("sandbox_core", "ghcr.io/x/hl:main-1")
    rig.service("sandbox_webui", OLD)
    done, log = rig("webui-org-rollout.sh", "--check", "sandbox")
    assert done.returncode == 0, done.stderr
    assert "service update" not in log


def test_an_image_the_config_does_not_pin_is_refused(rig):
    rig.service("sandbox_core", "ghcr.io/x/hl:main-1")
    rig.service("sandbox_webui", OLD)
    done, log = rig("webui-org-rollout.sh", "sandbox", IMAGE)
    assert done.returncode != 0 and "pins '<nothing>'" in done.stderr
    done, log = rig("webui-org-rollout.sh", "sandbox", IMAGE.split("@")[0])
    assert done.returncode != 0 and "not pinned by digest" in done.stderr
    assert "service update" not in log


@pytest.mark.parametrize("env", [{"FAKE_ROLLBACK": 1}, {"FAKE_UNHEALTHY": 1}])
def test_a_roll_that_does_not_come_up_healthy_is_not_deployed(rig, env):
    rig.service("sandbox_core", "ghcr.io/x/hl:main-1")
    rig.service("sandbox_webui", OLD)
    rel.pin(rig.root, "sandbox", IMAGE)
    done, _ = rig("webui-org-rollout.sh", "sandbox", IMAGE, HL_WEBUI_SMOKE_TRIES=2, **env)
    assert done.returncode != 0
    assert "NOT DEPLOYED" in done.stderr
    assert "DEPLOYED: sandbox" not in done.stdout


def test_a_fleet_release_leaves_the_org_on_its_own_pin(rig):
    rig.service("sandbox_core", "ghcr.io/x/hl:main-1")
    rig.service("sandbox_webui", IMAGE)
    (rig.state / "sandbox_webui.status").write_text("completed", encoding="utf-8")
    rig.service("acme_core", "ghcr.io/x/hl:main-1")
    rig.service("acme_webui", OLD)
    rel.pin(rig.root, "sandbox", IMAGE)
    done, log = rig("webui-rollout.sh")
    assert done.returncode == 0, done.stderr
    assert "current:  sandbox" in done.stdout and "updated:  acme" in done.stdout
    assert "sandbox_webui" not in "".join(l for l in log.splitlines() if "service update" in l)
    assert (rig.state / "sandbox_webui").read_text(encoding="utf-8") == IMAGE


def test_a_swap_that_fails_public_health_is_put_back(rig):
    rig.service("sandbox_core", "ghcr.io/x/hl:main-1")
    rig.service("sandbox_webui", OLD)
    rel.pin(rig.root, "sandbox", IMAGE)
    done, log = rig("webui-org-rollout.sh", "sandbox", IMAGE, HL_WEBUI_SMOKE_TRIES=2, FAKE_BAD_IMAGE=IMAGE)
    assert done.returncode != 0
    assert "RESTORED: sandbox_webui is back on " + OLD in done.stderr
    assert "NOT DEPLOYED" in done.stderr and "DEPLOYED: sandbox" not in done.stdout
    assert (rig.state / "sandbox_webui").read_text(encoding="utf-8").strip() == OLD
    assert [l for l in log.splitlines() if l.startswith("held=")] == ["held=1", "held=1"]


def test_a_restore_that_also_fails_says_so(rig):
    rig.service("sandbox_core", "ghcr.io/x/hl:main-1")
    rig.service("sandbox_webui", OLD)
    rel.pin(rig.root, "sandbox", IMAGE)
    done, _ = rig("webui-org-rollout.sh", "sandbox", IMAGE, HL_WEBUI_SMOKE_TRIES=2, FAKE_UNHEALTHY=1)
    assert done.returncode != 0
    assert "RESTORE FAILED" in done.stderr and "NOT DEPLOYED" in done.stderr


def test_a_swarm_rollback_needs_no_restore(rig):
    rig.service("sandbox_core", "ghcr.io/x/hl:main-1")
    rig.service("sandbox_webui", OLD)
    rel.pin(rig.root, "sandbox", IMAGE)
    done, log = rig("webui-org-rollout.sh", "sandbox", IMAGE, FAKE_ROLLBACK=1)
    assert done.returncode != 0 and "restoring" not in done.stderr
    assert log.count("docker service update") == 1


def test_a_fleet_release_from_a_stale_checkout_leaves_an_org_branch_image_alone(rig):
    """The fleet's checkout predates the org's pin: the sidecar is on its org image, the config
    here names none. The fleet rollout must not move it to the fleet image."""
    rig.service("sandbox_core", "ghcr.io/x/hl:main-1")
    rig.service("sandbox_webui", IMAGE)
    (rig.state / "sandbox_webui.status").write_text("completed", encoding="utf-8")
    done, log = rig("webui-rollout.sh", "sandbox")
    assert done.returncode == 0, done.stderr
    assert "sandbox(on-org-branch-image)" in done.stdout
    assert "service update" not in log
    assert (rig.state / "sandbox_webui").read_text(encoding="utf-8") == IMAGE


@pytest.mark.parametrize("parallel", ["1", "4"])
def test_a_batched_fleet_release_leaves_an_org_branch_image_alone(rig, parallel):
    """Orgs other than sandbox/acme go through the parallel batch, which calls fast_path directly:
    the org-branch guard must hold there too, not only in roll_org."""
    kuei_image = f"ghcr.io/seekmi-technologies/stevin-webui:org-kuei-0123456@{DIGEST}"
    (rig.root / "orgs" / "kuei").mkdir()
    (rig.root / "orgs" / "kuei" / "config.toml").write_text("[env]\n", encoding="utf-8")
    for org in ("kuei", "other"):
        rig.service(f"{org}_core", "ghcr.io/x/hl:main-1")
    (rig.root / "orgs" / "other").mkdir()
    (rig.root / "orgs" / "other" / "config.toml").write_text("[env]\n", encoding="utf-8")
    rig.service("kuei_webui", kuei_image)
    rig.service("other_webui", OLD)
    for org in ("kuei", "other"):
        (rig.state / f"{org}_webui.status").write_text("completed", encoding="utf-8")
    done, log = rig("webui-rollout.sh", HL_ROLLOUT_PARALLEL=parallel)
    assert done.returncode == 0, done.stderr
    assert "kuei(on-org-branch-image)" in done.stdout
    assert "kuei_webui" not in "".join(l for l in log.splitlines() if "service update" in l)
    assert (rig.state / "kuei_webui").read_text(encoding="utf-8") == kuei_image
    assert (rig.state / "other_webui").read_text(encoding="utf-8").strip() == "ghcr.io/x/webui:main-1"


def test_the_manager_session_stages_one_org_and_never_the_shared_checkout():
    stage = (ROOT / ".github/scripts/webui-org-release-stage.sh").read_text(encoding="utf-8")
    flow = (ROOT / ".github/workflows/webui-org-release.yml").read_text(encoding="utf-8")
    assert 'bin/_webui.sh bin/webui-org-rollout.sh base.toml "orgs/$ORG/config.toml"' in stage
    assert "-p '$GHCR_TOKEN'" not in flow and "--password-stdin" in flow
    for text in (stage, flow):
        code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
        assert "~/hl-ops" not in code and "rsync -az -e" not in code
        assert "deploy.sh" not in code and "webui-rollout.sh" not in code


@pytest.mark.parametrize("before", [
    '[env]\nA = "1"\n\n[deploy]\nwebui = true\n',
    '[env]\nA = "1"\n\n[deploy]\nwebui_image = "ghcr.io/x/webui:old"\nwebui = true\n',
    '[env]\nA = "1"\n',
])
def test_a_healthy_swap_pins_the_image_in_the_managers_checkout_and_nothing_else(rig, tmp_path, before):
    shared = tmp_path / "hl-ops"
    for org in ("sandbox", "acme"):
        (shared / "orgs" / org).mkdir(parents=True)
        (shared / "orgs" / org / "config.toml").write_text(before, encoding="utf-8")
    rig.service("sandbox_core", "ghcr.io/x/hl:main-1")
    rig.service("sandbox_webui", OLD)
    rel.pin(rig.root, "sandbox", IMAGE)
    done, _ = rig("webui-org-rollout.sh", "sandbox", IMAGE, HL_OPS_CHECKOUT=shared)
    assert done.returncode == 0, done.stderr
    got = tomllib.loads((shared / "orgs/sandbox/config.toml").read_text(encoding="utf-8"))
    want = tomllib.loads(before)
    want.setdefault("deploy", {})["webui_image"] = IMAGE
    assert got == want
    assert (shared / "orgs/acme/config.toml").read_text(encoding="utf-8") == before
    assert sorted(p.name for p in (shared / "orgs/sandbox").iterdir()) == ["config.toml"]


def test_a_failed_swap_leaves_the_managers_checkout_alone(rig, tmp_path):
    shared = tmp_path / "hl-ops"
    (shared / "orgs/sandbox").mkdir(parents=True)
    (shared / "orgs/sandbox/config.toml").write_text("[deploy]\nwebui = true\n", encoding="utf-8")
    rig.service("sandbox_core", "ghcr.io/x/hl:main-1")
    rig.service("sandbox_webui", OLD)
    rel.pin(rig.root, "sandbox", IMAGE)
    done, _ = rig("webui-org-rollout.sh", "sandbox", IMAGE, HL_OPS_CHECKOUT=shared,
                  HL_WEBUI_SMOKE_TRIES=2, FAKE_UNHEALTHY=1)
    assert done.returncode != 0
    assert (shared / "orgs/sandbox/config.toml").read_text(encoding="utf-8") == "[deploy]\nwebui = true\n"


def test_main_is_pinned_only_after_the_roll():
    flow = (ROOT / ".github/workflows/webui-org-release.yml").read_text(encoding="utf-8")
    roll, push = flow.index("bin/webui-org-rollout.sh '$ORG' '$IMAGE'"), flow.index("git push origin HEAD:main")
    assert roll < push and flow.count("git push") == 1 and "git revert" not in flow


def _released(rig, tmp_path):
    shared = tmp_path / "hl-ops"
    (shared / "orgs/sandbox").mkdir(parents=True)
    (shared / "orgs/sandbox/config.toml").write_text("[deploy]\nwebui = true\n", encoding="utf-8")
    rig.service("sandbox_core", "ghcr.io/x/hl:main-1")
    rig.service("sandbox_webui", OLD)
    rel.pin(rig.root, "sandbox", IMAGE)
    done, _ = rig("webui-org-rollout.sh", "sandbox", IMAGE, HL_OPS_CHECKOUT=shared)
    assert done.returncode == 0, done.stderr
    return shared


def test_verify_confirms_an_untouched_release_and_changes_nothing(rig, tmp_path):
    shared = _released(rig, tmp_path)
    done, log = rig("webui-org-rollout.sh", "--verify", "sandbox", IMAGE, HL_OPS_CHECKOUT=shared)
    assert done.returncode == 0 and "CONFIRMED" in done.stdout
    assert log.count("docker service update") == 1


def test_verify_fails_when_a_stale_deploy_put_the_old_image_back(rig, tmp_path):
    shared = _released(rig, tmp_path)
    rig.service("sandbox_webui", OLD)
    done, _ = rig("webui-org-rollout.sh", "--verify", "sandbox", IMAGE, HL_OPS_CHECKOUT=shared)
    assert done.returncode != 0 and "OVERWRITTEN" in done.stderr


def test_verify_fails_when_a_stale_sync_dropped_the_managers_pin(rig, tmp_path):
    shared = _released(rig, tmp_path)
    (shared / "orgs/sandbox/config.toml").write_text("[deploy]\nwebui = true\n", encoding="utf-8")
    done, _ = rig("webui-org-rollout.sh", "--verify", "sandbox", IMAGE, HL_OPS_CHECKOUT=shared)
    assert done.returncode != 0 and "OVERWRITTEN" in done.stderr


def test_the_flow_rechecks_main_before_the_swap_and_the_org_after_the_pin():
    flow = (ROOT / ".github/workflows/webui-org-release.yml").read_text(encoding="utf-8")
    recheck = flow.index('git diff --quiet HEAD origin/main -- "orgs/$ORG/config.toml"')
    roll, push = flow.index("bin/webui-org-rollout.sh '$ORG' '$IMAGE'"), flow.index("git push origin HEAD:main")
    assert recheck < roll < push < flow.index("bin/webui-org-rollout.sh --verify '$ORG' '$IMAGE'")
