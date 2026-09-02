"""bin/db-backup.sh — the four things that make a dump trustworthy.

A backup that silently half-works is worse than no backup, because it is the thing
someone reaches for on the day everything else has already gone wrong. So: the client
must not be older than the server, the file must land on the HOST rather than inside
whichever container ran the script, a dump must not start when the disk cannot hold it,
and retention must never leave an org with nothing.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def rig(tmp_path):
    repo = tmp_path / "hl-ops"
    (repo / "bin").mkdir(parents=True)
    for name in ("db-backup.sh", "_pgenv.sh"):
        shutil.copy(ROOT / "bin" / name, repo / "bin" / name)
    (repo / "orgs" / "probe").mkdir(parents=True)
    (repo / "orgs" / "probe" / "secrets.enc").write_text("# enc\n", encoding="utf-8")
    backups = tmp_path / "backups"
    calls = tmp_path / "calls.log"
    calls.write_text("", encoding="utf-8")

    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    _exe(bindir / "sops", '#!/usr/bin/env bash\nprintf "pg_password=hunter2\\n"\n')
    _exe(bindir / "df", '#!/usr/bin/env bash\necho Avail\necho "${FAKE_AVAIL_KB:-999999999}"\n')
    _exe(bindir / "docker", '''#!/usr/bin/env bash
set -u
echo "docker $*" >> "$CALLS"
case "$1 ${2:-}" in
  "service inspect")
      [[ "${FAKE_PG_SERVICE:-1}" == "1" ]] || exit 1
      echo "pgvector/pgvector:pg16@sha256:deadbeef" ;;
  "run --rm")
      if [[ "$*" == *"mkdir -p"* ]]; then
        # `-v <host dir>:/backups` again, and the daemon runs as ROOT: it creates the
        # host directory regardless of what the CALLER may write. That asymmetry is the
        # whole point of routing the mkdir through here.
        host_dir=""; prev=""
        for arg in "$@"; do
          [[ "$prev" == "-v" ]] && host_dir="${arg%%:*}"
          prev="$arg"
        done
        org="${@: -3:1}"
        # The daemon is ROOT and is not bound by the caller's permissions on the parent.
        # A fake that just ran `mkdir` as the test user would model the bug, not the fix,
        # so widen / create / restore to stand in for that privilege.
        mode="$(stat -c %a "$host_dir" 2>/dev/null || echo 755)"
        chmod u+w "$host_dir" 2>/dev/null || true
        mkdir -p "$host_dir/$org"
        chmod "$mode" "$host_dir" 2>/dev/null || true
      elif [[ "$*" == *" psql "* ]]; then
        if [[ "$*" == *alembic_version* ]]; then echo "${FAKE_HEAD:-c8c0}"
        else echo "${FAKE_DB_BYTES:-1048576}"; fi
      elif [[ "$*" == *" pg_dump "* ]]; then
        # `-v <host dir>:/backups` is resolved by the HOST daemon, so a real pg_dump
        # writing to /backups/<name> lands in that host directory. Mimic exactly that.
        host_dir=""; out=""
        prev=""
        for arg in "$@"; do
          [[ "$prev" == "-v" ]] && host_dir="${arg%%:*}"
          [[ "$prev" == "-f" ]] && out="$arg"
          prev="$arg"
        done
        mkdir -p "$host_dir"
        printf 'PGDMP-fake' > "$host_dir/$(basename "$out")"
      fi ;;
esac
exit 0
''')

    def run(**env):
        done = subprocess.run(
            ["bash", str(repo / "bin" / "db-backup.sh"), "probe"],
            cwd=repo, capture_output=True, text=True,
            env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}",
                 "CALLS": str(calls), "BACKUP_DIR": str(backups),
                 "HL_PG_HOST": "pg", "HL_PG_PORT": "5432",
                 "HL_PG_DBNAME": "hl_probe", "HL_PG_USER": "probe",
                 "HL_PG_PASSWORD": "hunter2",
                 **{k: str(v) for k, v in env.items()}},
        )
        return done, calls.read_text(encoding="utf-8"), backups / "probe"

    return run


def test_the_dump_lands_on_the_host_through_a_bind_mount(rig):
    """Written with `-v <dir>:/backups` and `pg_dump -f /backups/...`, never a `>` redirect.

    The daemon resolves `-v` against the HOST, so the file lands on the manager whether
    the script was launched from an operator's shell or from inside the fleet-bot
    container. A stdout redirect would put it in the caller's filesystem — which for the
    bot means a dump that vanishes with the container it was written into."""
    done, log, org_dir = rig()
    assert done.returncode == 0, done.stderr
    dumps = list(org_dir.glob("*.dump"))
    assert len(dumps) == 1, done.stdout
    assert dumps[0].read_text() == "PGDMP-fake"
    pg_dump_call = next(ln for ln in log.splitlines() if " pg_dump " in ln)
    assert f"-v {org_dir}:/backups" in pg_dump_call
    assert "-f /backups/" in pg_dump_call


def test_the_dump_is_named_for_the_revision_it_restores_to(rig):
    """A dump whose head has to be guessed is a dump nobody dares use."""
    done, _, org_dir = rig(FAKE_HEAD="53162887d0ee")
    assert done.returncode == 0, done.stderr
    assert list(org_dir.glob("*-53162887d0ee.dump"))


def test_the_client_comes_from_the_server_so_it_is_never_older(rig):
    """pg_dump refuses a server newer than itself. Taking the image off the running
    postgres service means the fleet can bump Postgres without silently breaking backups
    on a hardcoded tag nobody remembers to update."""
    _, log, _ = rig()
    assert "service inspect" in log
    assert "pgvector/pgvector:pg16 pg_dump" in log


def test_it_refuses_rather_than_half_writing_when_the_disk_is_short(rig):
    """Running out of space mid-dump leaves a truncated file that LOOKS like a backup.
    The manager is the swap-pressured box and this writes under /opt/hl-fleet, so this is
    a real Tuesday, not a hypothetical."""
    done, log, org_dir = rig(FAKE_DB_BYTES=10 * 1024**3, FAKE_AVAIL_KB=1024)
    assert done.returncode != 0
    assert "REFUSING" in done.stderr
    assert " pg_dump " not in log
    assert not list(org_dir.glob("*.dump"))


def test_retention_prunes_the_oldest_and_never_empties_the_directory(rig):
    """Pruning happens AFTER a successful dump, never before: freeing space for a dump
    that then fails would trade a real backup for no backup."""
    for i in range(3):
        done, _, org_dir = rig(BACKUP_KEEP=2, FAKE_HEAD=f"rev{i}")
        assert done.returncode == 0, done.stderr
        # Same-second filenames would collide; nudge mtimes so `ls -1t` is deterministic.
        for age, path in enumerate(sorted(org_dir.glob("*.dump"))):
            os.utime(path, (1_000_000 + age, 1_000_000 + age))
    remaining = sorted(p.name for p in org_dir.glob("*.dump"))
    assert len(remaining) == 2, remaining


def test_the_latest_pointer_is_written_for_the_failure_message(rig):
    """deploy.sh and the bot's failure card both need to name the dump they just took."""
    done, _, org_dir = rig()
    assert done.returncode == 0, done.stderr
    assert (org_dir / ".latest").read_text().strip().endswith(".dump")


def test_the_org_directory_is_created_through_the_daemon_not_a_host_mkdir(rig, tmp_path):
    """The regression that took an org down.

    bin/db-backup.sh runs as root inside the fleet-bot container and as the unprivileged
    CD user over SSH, and /opt/hl-fleet is root-owned. A host `mkdir -p` is therefore
    green on one route and EACCES on the other — and since deploy.sh calls this AFTER
    quiescing, the org stays down over a directory. Routing it through the daemon, which
    is root either way, is what makes the two routes agree.

    Modelled here by making the backups root unwritable by the caller: a host mkdir cannot
    create anything underneath it, so a passing run proves the daemon did it."""
    if os.geteuid() == 0:
        pytest.skip("root can write anywhere, so this proves nothing as root")
    backups = tmp_path / "backups"
    backups.mkdir()
    backups.chmod(0o555)
    try:
        done, log, org_dir = rig()
        assert done.returncode == 0, f"stderr:\n{done.stderr}"
        assert any("mkdir -p" in ln for ln in log.splitlines()), (
            "the directory was not created through the daemon:\n" + log)
    finally:
        backups.chmod(0o755)


def test_the_created_directory_is_handed_back_to_the_caller(rig):
    """Everything after the dump — df, the retention rm, the .latest pointer — runs on the
    HOST as whoever invoked this. A root-owned directory would fail all three for CD."""
    done, log, _ = rig()
    assert done.returncode == 0, done.stderr
    mkdir_call = next(ln for ln in log.splitlines() if "mkdir -p" in ln)
    assert f"chown" in mkdir_call
    assert f"{os.getuid()}" in mkdir_call and f"{os.getgid()}" in mkdir_call
