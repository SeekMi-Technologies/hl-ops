"""bin/_flock.sh — one mutex for every fleet-mutating op, bot or CI.

The bot's asyncio exec_lock is invisible outside its process, so a CI/SSH run of the same
scripts on the host could race a bot upgrade. These tests drive the sourced helper with a
lock dir under tmp_path: a second runner waits and then gives up, a nested script reuses
the held lock instead of deadlocking on it, and an unopenable lock warns but still runs.
"""
import os
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FLOCK = ROOT / "bin" / "_flock.sh"


def _script(body: str) -> str:
    return f'set -euo pipefail\nsource "{FLOCK}"\n{body}\n'


def _env(lock_dir: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("HL_FLEET_LOCK")}
    return {**env, "HL_FLEET_LOCK_DIR": str(lock_dir), **extra}


def test_second_runner_gives_up_while_the_first_holds_the_lock(tmp_path):
    holder = subprocess.Popen(["bash", "-c", _script("echo held; sleep 5")],
                              env=_env(tmp_path), stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        t0 = time.monotonic()
        late = subprocess.run(["bash", "-c", _script("echo ran")],
                              env=_env(tmp_path, HL_FLEET_LOCK_WAIT="1"),
                              capture_output=True, text=True)
        assert late.returncode == 1
        assert "ran" not in late.stdout
        assert "still holds" in late.stderr
        assert time.monotonic() - t0 < 4
    finally:
        holder.kill()
        holder.wait()


def test_nested_script_reuses_the_held_lock(tmp_path):
    inner = tmp_path / "inner.sh"
    inner.write_text(_script("echo inner-ran"), encoding="utf-8")
    outer = subprocess.run(
        ["bash", "-c", _script(f'bash "{inner}"')],
        env=_env(tmp_path, HL_FLEET_LOCK_WAIT="1"), capture_output=True, text=True)
    assert outer.returncode == 0, outer.stderr
    assert "inner-ran" in outer.stdout


def test_unopenable_lock_warns_and_runs_unlocked(tmp_path):
    missing = tmp_path / "no" / "such" / "dir"
    done = subprocess.run(["bash", "-c", _script("echo ran")],
                          env=_env(missing, GITHUB_ACTIONS="true"),
                          capture_output=True, text=True)
    assert done.returncode == 0
    assert "ran" in done.stdout
    assert "::warning::" in done.stdout
    assert "WITHOUT the fleet op mutex" in done.stderr
