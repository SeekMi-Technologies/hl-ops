"""bin/webui-rollout.sh: which orgs get the fast path, which get deploy.sh, which are left alone.

A webui release used to run the full bin/deploy.sh for every org. That re-rendered core too,
so every release restarted every core (shipping unrelated base.toml drift) and paid core's
240 s monitor per org — ~85 min for the fleet. These tests pin the cheap behaviour: an org
already on the sidecar only gets `docker service update --image` on its webui service.

Fakes for docker/curl/deploy.sh on PATH; swarm state is one file per service.
"""
import os
import fcntl
import signal
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
NEW = "ghcr.io/x/webui:main-new"
OLD = "ghcr.io/x/webui:main-old"


def _exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def rig(tmp_path):
    repo = tmp_path / "hl-ops"
    (repo / "bin").mkdir(parents=True)
    shutil.copy(ROOT / "bin" / "webui-rollout.sh", repo / "bin" / "webui-rollout.sh")
    shutil.copy(ROOT / "bin" / "_webui.sh", repo / "bin" / "_webui.sh")
    (repo / "base.toml").write_text(
        f'[fleet]\ndomain = "example.test"\nwebui = true\nwebui_image = "{NEW}"\n',
        encoding="utf-8")
    calls = tmp_path / "calls.log"
    calls.write_text("", encoding="utf-8")
    state = tmp_path / "swarm"
    state.mkdir()

    # deploy.sh stub: records the call and whether it ran under the rollout's lock.
    _exe(repo / "bin" / "deploy.sh",
         '#!/usr/bin/env bash\necho "deploy.sh $* held=${HL_FLEET_LOCK_HELD:-}" >> "$CALLS"\n'
         'exit "${FAKE_DEPLOY_RC:-0}"\n')

    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    _exe(bindir / "sleep", "#!/usr/bin/env bash\nexit 0\n")
    # login-options answers 200 only for orgs listed in FAKE_NEW_CORES.
    _exe(bindir / "curl", '''#!/usr/bin/env bash
echo "curl $*" >> "$CALLS"
url="${@: -1}"; host="${url#https://}"; org="${host%%.*}"
if [[ "$url" == */api/login-options ]]; then
  [[ " ${FAKE_NEW_CORES:-} " == *" $org "* ]] && echo 200 || echo 404; exit 0
fi
[[ " ${FAKE_UNHEALTHY:-} " == *" $org "* ]] && exit 22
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
    org="${svc%_webui}"
    echo "start $org held=${HL_FLEET_LOCK_HELD:-}" >> "$CALLS"
    if [[ " ${FAKE_KILL_WORKER:-} " == *" $org "* ]]; then
      kill -KILL "$PPID"
      exit 1
    fi
    /bin/sleep "${FAKE_UPDATE_SLEEP:-0}"
    if [[ " ${FAKE_ROLLBACK:-} " == *" $org "* ]]; then echo rollback_completed > "$f.status"
    else
      [[ "$*" == *--force* ]] && echo forced >> "$CALLS"
      while (( $# )); do [[ "$1" == --image ]] && { echo "$2@sha256:abc" > "$f"; }; shift; done
      echo completed > "$f.status"
    fi
    echo "finish $org" >> "$CALLS" ;;
  "service ps") ;;
esac
exit 0
''')

    def org(name, core="ghcr.io/x/hl:main-1", webui=None, config="[deploy]\n"):
        d = repo / "orgs" / name
        d.mkdir(parents=True)
        (d / "config.toml").write_text(config, encoding="utf-8")
        if core:
            (state / f"{name}_core").write_text(core, encoding="utf-8")
        if webui:
            (state / f"{name}_webui").write_text(webui, encoding="utf-8")

    def start(*args, **env):
        return subprocess.Popen(
            ["bash", str(repo / "bin" / "webui-rollout.sh"), *args],
            cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}",
                 "CALLS": str(calls), "SWARM": str(state),
                 "HL_FLEET_LOCK_DIR": str(tmp_path),
                 **{k: str(v) for k, v in env.items()}},
        )
    def run(*args, **env):
        process = start(*args, **env)
        stdout, stderr = process.communicate(timeout=120)
        done = subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)
        return done, calls.read_text(encoding="utf-8")

    run.org = org
    run.state = state
    run.lock = tmp_path / ".fleet-op.lock"
    run.start = start
    run.calls = calls
    return run


def test_an_org_on_the_sidecar_only_gets_its_webui_image_swapped(rig):
    rig.org("sandbox", webui=OLD)
    done, log = rig()
    assert done.returncode == 0, done.stderr
    assert f"docker service update --with-registry-auth --detach=false --quiet --image {NEW} sandbox_webui" in log
    assert "deploy.sh" not in log
    assert "sandbox_core" not in log.replace("service inspect --format {{ (index .Spec.TaskTemplate.ContainerSpec.Image) }} sandbox_core", "")
    assert "https://sandbox.example.test/__webui/health" in log
    assert "updated:  sandbox" in done.stdout


def test_an_org_already_on_the_image_is_not_touched(rig):
    rig.org("sandbox", webui=f"{NEW}@sha256:abc")
    done, log = rig()
    assert done.returncode == 0, done.stderr
    assert "service update" not in log
    assert "current:  sandbox" in done.stdout


def test_an_old_core_without_the_sidecar_is_skipped_without_a_deploy(rig):
    rig.org("dkuios")
    done, log = rig()
    assert done.returncode == 0, done.stderr
    assert "deploy.sh" not in log
    assert "dkuios(core-too-old)" in done.stdout


def test_a_newly_eligible_core_gets_the_full_deploy_under_the_lock(rig):
    rig.org("freya", core="ghcr.io/x/hl:main-2@sha256:def")
    done, log = rig(FAKE_NEW_CORES="freya")
    assert done.returncode == 0, done.stderr
    assert "deploy.sh freya ghcr.io/x/hl:main-2@sha256:def held=1" in log


def test_an_explicit_webui_true_org_is_deployed_without_the_probe(rig):
    rig.org("acme", config="[deploy]\nwebui = true\n")
    done, log = rig()
    assert done.returncode == 0, done.stderr
    assert "api/login-options" not in log
    assert "deploy.sh acme" in log


def test_opted_out_and_unprovisioned_orgs_are_skipped(rig):
    rig.org("amy", core=None)
    rig.org("elise", config="[deploy]\nwebui = false\n")
    done, log = rig()
    assert done.returncode == 0, done.stderr
    assert "amy(not-provisioned)" in done.stdout
    assert "elise(opted-out)" in done.stdout
    assert "service update" not in log and "deploy.sh" not in log


def test_a_rolled_back_webui_stops_the_rollout(rig):
    rig.org("sandbox", webui=OLD)
    rig.org("zeta", webui=OLD)
    done, log = rig(FAKE_ROLLBACK="sandbox")
    assert done.returncode == 1
    assert "FAILED:   sandbox" in done.stderr
    assert "zeta_webui" not in log


def test_an_unhealthy_webui_stops_the_rollout(rig):
    rig.org("sandbox", webui=OLD)
    rig.org("zeta", webui=OLD)
    done, log = rig(FAKE_UNHEALTHY="sandbox", HL_WEBUI_SMOKE_TRIES=2)
    assert done.returncode == 1
    assert "zeta_webui" not in log


def test_a_busy_lock_defers_the_org_instead_of_failing_the_release(rig):
    """2026-11-19: one CD deploy held the lock 900 s and killed the whole release mid-fleet."""
    rig.org("freya")
    rig.org("zeta", webui=OLD)
    rig.lock.touch()
    holder = subprocess.Popen(["flock", str(rig.lock), "sleep", "30"])
    try:
        import time
        time.sleep(0.3)
        done, log = rig(FAKE_NEW_CORES="freya", HL_ROLLOUT_LOCK_WAIT=0, HL_FLEET_LOCK_WAIT=0)
    finally:
        holder.kill()
    # freya's busy lock did not stop the loop: zeta was reached too (and also deferred, since
    # the fast path takes the same lock). Nothing was written while the lock was held.
    assert "zeta_webui" in log
    assert "service update" not in log and "deploy.sh freya" not in log
    assert "DEFERRED: zeta freya" in done.stderr
    assert done.returncode == 1


@pytest.mark.parametrize("parallel", [1, 4])
def test_a_failed_full_deploy_stops_the_rollout(rig, parallel):
    rig.org("freya")
    rig.org("zeta", webui=OLD)
    done, log = rig(FAKE_NEW_CORES="freya", FAKE_DEPLOY_RC=1,
                    HL_ROLLOUT_PARALLEL=parallel)
    assert done.returncode == 1
    assert "FAILED:   freya" in done.stderr
    if parallel == 1:
        assert "zeta_webui" not in log
    else:
        assert "updated:  zeta" in done.stdout


def test_a_rerun_does_not_wave_through_an_unhealthy_canary(rig):
    """Codex/Devin on #192: spec already on the image is not proof it works."""
    rig.org("sandbox", webui=f"{NEW}@sha256:abc")
    rig.org("zeta", webui=OLD)
    done, log = rig(FAKE_UNHEALTHY="sandbox", HL_WEBUI_SMOKE_TRIES=2)
    assert done.returncode == 1
    assert "FAILED:   sandbox" in done.stderr
    assert "zeta_webui" not in log


def test_a_paused_update_on_the_right_image_is_forced(rig):
    rig.org("sandbox", webui=f"{NEW}@sha256:abc")
    (rig.state / "sandbox_webui.status").write_text("paused", encoding="utf-8")
    done, log = rig()
    assert done.returncode == 0, done.stderr
    assert "forced" in log
    assert "updated:  sandbox" in done.stdout


def test_the_fast_path_runs_under_the_fleet_lock(rig):
    """A core deploy that rendered the old webui pin must not re-apply it over ours."""
    rig.org("sandbox", webui=OLD)
    rig.lock.touch()
    holder = subprocess.Popen(["flock", str(rig.lock), "sleep", "30"])
    try:
        import time
        time.sleep(0.3)
        done, log = rig(HL_ROLLOUT_LOCK_WAIT=0, HL_FLEET_LOCK_WAIT=0)
    finally:
        holder.kill()
    assert "service update" not in log
    assert "DEFERRED: sandbox" in done.stderr
    assert done.returncode == 1


def test_a_deferred_enable_that_lost_its_gate_is_not_reported_enabled(rig):
    """deploy.sh re-probes; if the core stopped qualifying it renders no sidecar."""
    rig.org("freya")
    rig.lock.touch()
    holder = subprocess.Popen(["flock", str(rig.lock), "sleep", "1"])
    try:
        import time
        time.sleep(0.3)
        done, log = rig(FAKE_NEW_CORES="freya", HL_ROLLOUT_LOCK_WAIT=0, HL_FLEET_LOCK_WAIT=5)
    finally:
        holder.kill()
    assert done.returncode == 0, done.stderr
    assert "deploy.sh freya" in log
    assert "freya(core-too-old)" in done.stdout
    assert "enabled:  none" in done.stdout


@pytest.mark.parametrize("parallel", [1, 2, 4])
def test_bounded_parallel_updates_follow_canaries(rig, parallel):
    for org in ["sandbox", "acme", "alpha", "beta", "gamma", "omega", "zeta"]:
        rig.org(org, webui=OLD)
    done, log = rig(HL_ROLLOUT_PARALLEL=parallel, FAKE_UPDATE_SLEEP=0.15)
    assert done.returncode == 0, done.stderr
    active = set()
    peak = 0
    finished = set()
    for line in log.splitlines():
        if line.startswith("start "):
            _, org, held = line.split()
            assert held == "held=1"
            if org not in {"sandbox", "acme"}:
                assert {"sandbox", "acme"} <= finished
            if org == "acme":
                assert "sandbox" in finished
            active.add(org)
            peak = max(peak, len(active))
        elif line.startswith("finish "):
            org = line.split()[1]
            active.remove(org)
            finished.add(org)
    assert peak == parallel
    assert not active
    depth = 0
    for line in done.stdout.splitlines():
        if line.startswith("::group::"):
            assert depth == 0
            depth += 1
        elif line == "::endgroup::":
            depth -= 1
    assert depth == 0
    for org in finished:
        assert f"::group::webui rollout (fast): {org} → {NEW}" in done.stdout


def test_batch_failure_drains_workers_without_starting_more(rig):
    for org in ["alpha", "beta", "gamma", "omega"]:
        rig.org(org, webui=OLD)
    rig.org("full", config="[deploy]\nwebui = true\n")
    done, log = rig(HL_ROLLOUT_PARALLEL=2, FAKE_UPDATE_SLEEP=0.2,
                    FAKE_ROLLBACK="alpha beta")
    assert done.returncode == 1
    assert "start alpha" in log and "start beta" in log
    assert "finish alpha" in log and "finish beta" in log
    assert "start gamma" not in log and "start omega" not in log
    assert "deploy.sh" not in log
    failed = next(line for line in done.stderr.splitlines() if "FAILED:   " in line)
    assert "alpha" in failed and "beta" in failed


def test_busy_lock_defers_entire_batch_and_is_released(rig):
    for org in ["alpha", "beta", "gamma"]:
        rig.org(org, webui=OLD)
    rig.lock.touch()
    with rig.lock.open() as lock:
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX)
        done, log = rig(HL_ROLLOUT_LOCK_WAIT=0, HL_FLEET_LOCK_WAIT=0)
    assert done.returncode == 1
    assert "start " not in log
    assert "DEFERRED: alpha beta gamma" in done.stderr
    done, log = rig(FAKE_UPDATE_SLEEP=0.05)
    assert done.returncode == 0, done.stderr
    with rig.lock.open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize("value", ["0", "-1", "abc"])
def test_invalid_parallel_limit_is_rejected(rig, value):
    done, log = rig(HL_ROLLOUT_PARALLEL=value)
    assert done.returncode == 1
    assert "must be a positive integer" in done.stderr
    assert not log


@pytest.mark.parametrize("kill_worker", [False, True])
def test_batch_cleans_up_and_handles_a_worker_without_status(rig, tmp_path, kill_worker):
    scratch = tmp_path / "batch-temp"
    scratch.mkdir()
    for org in ["alpha", "beta", "gamma"]:
        rig.org(org, webui=OLD)
    done, log = rig(HL_ROLLOUT_PARALLEL=2, FAKE_UPDATE_SLEEP=0.1,
                    FAKE_KILL_WORKER="alpha" if kill_worker else "", TMPDIR=scratch)
    assert done.returncode == (1 if kill_worker else 0), done.stderr
    assert not list(scratch.iterdir())
    if kill_worker:
        assert "FAILED:   alpha" in done.stderr
        assert "start gamma" not in log
        assert "finish beta" in log


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
def test_interrupted_batch_drains_workers_before_releasing_lock(rig, tmp_path, sig):
    for org in ["alpha", "beta", "gamma"]:
        rig.org(org, webui=OLD)
    scratch = tmp_path / "batch-temp"
    scratch.mkdir()
    process = rig.start(HL_ROLLOUT_PARALLEL=2, FAKE_UPDATE_SLEEP=0.8, TMPDIR=scratch)
    try:
        deadline = time.monotonic() + 5
        while rig.calls.read_text().count("start ") < 2:
            assert process.poll() is None
            assert time.monotonic() < deadline
            time.sleep(0.01)
        process.send_signal(sig)
        time.sleep(0.1)
        assert "finish " not in rig.calls.read_text()
        assert process.poll() is None
        with rig.lock.open() as lock:
            with pytest.raises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stdout, stderr = process.communicate(timeout=5)
        assert process.returncode == 128 + sig, (stdout, stderr)
        log = rig.calls.read_text()
        assert "finish alpha" in log and "finish beta" in log
        assert "start gamma" not in log
        assert not list(scratch.iterdir())
        with rig.lock.open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=5)


@pytest.mark.parametrize("unhealthy", [False, True])
def test_current_noncanary_health_gates_batch_on_retry(rig, unhealthy):
    rig.org("alpha", webui=OLD)
    rig.org("zeta", webui=OLD)
    done, _ = rig(FAKE_UNHEALTHY="alpha", HL_WEBUI_SMOKE_TRIES=1,
                  HL_ROLLOUT_PARALLEL=1)
    assert done.returncode == 1
    done, log = rig(FAKE_UNHEALTHY="alpha" if unhealthy else "", HL_WEBUI_SMOKE_TRIES=1)
    assert done.returncode == (1 if unhealthy else 0), done.stderr
    if unhealthy:
        assert "FAILED:   alpha" in done.stderr
        assert "start zeta" not in log
    else:
        assert "current:  alpha" in done.stdout
        assert "start zeta" in log


@pytest.mark.parametrize("parallel", [1, 4])
def test_unknown_selected_org_is_skipped_without_blocking_valid_org(rig, parallel):
    rig.org("zeta", webui=OLD)
    done, log = rig("retired-org", "zeta", HL_ROLLOUT_PARALLEL=parallel)
    assert done.returncode == 0, done.stderr
    assert "retired-org(not-provisioned)" in done.stdout
    assert "updated:  zeta" in done.stdout
    assert "start zeta" in log


def test_worker_inherits_cancellation_between_launch_check_and_fork(tmp_path):
    script = (ROOT / "bin/webui-rollout.sh").read_text()
    batch = script.split("batch() {", 1)[1].split("\nif (( parallel == 1 ));", 1)[0]
    batch = batch.replace("      (\n", "      interrupted=143\n      (\n", 1)
    harness = '''set -euo pipefail
batch_orgs=(alpha) batch_images=(image) batch_domains=(example.test)
parallel=4 failed=""
fast_path() { echo "UNEXPECTED UPDATE"; }
record() { echo "UNEXPECTED RECORD"; }
batch() {''' + batch + "\nbatch || exit $?\n"
    done = subprocess.run(["bash", "-c", harness], capture_output=True, text=True,
                          timeout=5, env={**os.environ, "TMPDIR": str(tmp_path)})
    assert done.returncode == 143, (done.stdout, done.stderr)
    assert "CANCELLED: alpha" in done.stdout
    assert "UNEXPECTED" not in done.stdout
    assert "FAILED" not in done.stdout + done.stderr
    assert not list(tmp_path.iterdir())
