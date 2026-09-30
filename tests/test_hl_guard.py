"""What bin/hl-guard.sh decides to say — and how often.

The guard is the fleet's tripwire on the manager box: cron runs it every 5
minutes, it reads memory/disk/swarm state, and a breach becomes ONE webhook
POST to the Devin remediation automation. It never remediates — all mutations
live in the spawned session — so the tests here only assert on the CURL the
script did or did not make, driven by fakes on PATH:

  * memory / disk fire immediately; a sustained breach refires at most every
    COOLDOWN_S per kind (the last_<kind> timestamp files are the memory of it).
  * service only fires on the SECOND consecutive check with seen<desired —
    one tick of grace, because a rolling deploy dips replicas for a few
    seconds and must not page.
  * no env file at all (fresh box, or webhook not wired yet) means exit 0
    silently — install order is allowed to be script-first.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

MEM_TOTAL_KB = 1_887_232
MEM_OK_KB = 811_008      # ~791 MiB — the box's real steady-state headroom
MEM_LOW_KB = 204_800     # 200 MiB — below the 300 MiB threshold


def _exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def rig(tmp_path):
    env_file = tmp_path / "hl-guard.env"
    state_dir = tmp_path / "state"
    log_file = tmp_path / "guard.log"
    meminfo = tmp_path / "meminfo"
    services = tmp_path / "services"
    calls = tmp_path / "calls.log"
    calls.write_text("", encoding="utf-8")

    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    _exe(bindir / "docker", '''#!/usr/bin/env bash
echo "docker $*" >> "$CALLS"
case "${1:-} ${2:-}" in
  "service ls") cat "$FAKE_SERVICES" 2>/dev/null ;;
  "stats --no-stream") echo "fleetbot_bot.1 55MiB / 1.8GiB" ;;
esac
exit 0
''')
    _exe(bindir / "curl", '''#!/usr/bin/env bash
echo "curl $*" >> "$CALLS"
# last argv is the payload; the pipeline needs its own line for -d parsing
exit 0
''')
    _exe(bindir / "df", '''#!/usr/bin/env bash
echo "df $*" >> "$CALLS" >&2 || true
printf 'Filesystem     1024-blocks     Used Available Capacity Mounted on\\n'
printf '/dev/vda3       41943040 %s %s      %s%% /\\n' "${FAKE_DF_USED:-26000000}" "15943040" "${FAKE_DF_PCT:-62}"
exit 0
''')
    _exe(bindir / "ps", '''#!/usr/bin/env bash
printf '%s\\n' "COMMAND %MEM RSS" "dockerd 7.0 135336" "postgres 6.9 133700"
exit 0
''')

    def write_env():
        env_file.write_text(
            "HL_GUARD_WEBHOOK_URL=https://app.devin.ai/api/webhooks/x\n"
            "HL_GUARD_WEBHOOK_SECRET=s3cr3t\n", encoding="utf-8")

    def run(*, mem_avail_kb=MEM_OK_KB, services_text="", write_env_file=True,
            extra_env=None):
        meminfo.write_text(
            f"MemTotal:       {MEM_TOTAL_KB} kB\n"
            f"MemFree:          100000 kB\n"
            f"MemAvailable:   {mem_avail_kb} kB\n"
            "Buffers:          200000 kB\n", encoding="utf-8")
        services.write_text(services_text, encoding="utf-8")
        if write_env_file:
            write_env()
        elif env_file.exists():
            env_file.unlink()
        calls.write_text("", encoding="utf-8")  # each run asserts on its OWN calls
        done = subprocess.run(
            ["bash", str(ROOT / "bin" / "hl-guard.sh")],
            cwd=tmp_path, capture_output=True, text=True,
            env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}",
                 "CALLS": str(calls), "FAKE_SERVICES": str(services),
                 "HL_GUARD_ENV_FILE": str(env_file),
                 "HL_GUARD_STATE_DIR": str(state_dir),
                 "HL_GUARD_LOG": str(log_file),
                 "HL_GUARD_MEMINFO": str(meminfo),
                 **(extra_env or {})},
        )
        return done, calls.read_text(encoding="utf-8")

    return run, calls, state_dir


def _fires(log: str) -> list[str]:
    """The kind(s) this run POSTed — parse the -d payload out of the curl line."""
    for line in log.splitlines():
        if line.startswith("curl ") and '"kind":"' in line:
            return line.split('"kind":"', 1)[1].split('"', 1)[0].split(",")
    return []


def test_no_env_file_exits_silently(rig):
    """A box with the script but no wired webhook must not error in cron — the
    install order is script-first on purpose."""
    run, calls, _ = rig
    done, log = run(mem_avail_kb=MEM_LOW_KB, write_env_file=False)
    assert done.returncode == 0, done.stderr
    assert "curl" not in log


def test_memory_breach_fires_once_with_secret_and_context(rig):
    run, calls, _ = rig
    done, log = run(mem_avail_kb=MEM_LOW_KB)
    assert done.returncode == 0, done.stderr
    kinds = _fires(log)
    assert kinds == ["memory"], log
    assert "X-Webhook-Secret: s3cr3t" in log
    assert '"mem_available_mb":200' in log
    assert '"host":"ola-box-6"' in log
    # immediate second run hits the per-kind cooldown — same breach, no refire
    done, log = run(mem_avail_kb=MEM_LOW_KB)
    assert _fires(log) == [], log


def test_sustained_breach_refires_after_cooldown(rig):
    run, calls, state_dir = rig
    run(mem_avail_kb=MEM_LOW_KB)
    # age the last-fire stamp beyond COOLDOWN_S and the SAME breach refires
    stamp = state_dir / "last_memory"
    old = int(stamp.read_text()) - 8000
    stamp.write_text(str(old), encoding="utf-8")
    done, log = run(mem_avail_kb=MEM_LOW_KB)
    assert _fires(log) == ["memory"], log


def test_disk_breach_fires_disk_kind(rig):
    run, calls, _ = rig
    done, log = run(extra_env={"FAKE_DF_PCT": "85"})
    assert _fires(log) == ["disk"], log


def test_service_down_needs_two_consecutive_checks(rig):
    """One dipped sample is a rolling deploy, not an outage."""
    run, calls, _ = rig
    bad = "steve_core 0/1\nacme_core 1/1\n"
    done, log = run(services_text=bad)
    assert _fires(log) == [], log            # first sighting: grace
    done, log = run(services_text=bad)
    kinds = _fires(log)
    assert kinds == ["service"], log
    assert "steve_core=0/1" in log           # context names the down service
    # recovered → counter resets; a new dip needs its own two sightings
    done, log = run(services_text="steve_core 1/1\nacme_core 1/1\n")
    assert _fires(log) == [], log
    done, log = run(services_text=bad)
    assert _fires(log) == [], log


def test_combined_breach_reports_both_kinds(rig):
    run, calls, _ = rig
    done, log = run(mem_avail_kb=MEM_LOW_KB, extra_env={"FAKE_DF_PCT": "85"})
    kinds = _fires(log)
    assert set(kinds) == {"memory", "disk"}, log


def test_healthy_box_posts_nothing(rig):
    run, calls, _ = rig
    done, log = run(services_text="acme_core 1/1\nsteve_core 1/1\n")
    assert done.returncode == 0, done.stderr
    assert _fires(log) == []
    assert "curl" not in log
