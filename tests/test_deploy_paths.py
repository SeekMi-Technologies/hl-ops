"""Which of the three paths does a deploy take, and in what order does it do things.

bin/deploy.sh used to have one path: migrate, then roll start-first. That is right for
the deploy it was written for (nothing pending, or an expand-only migration) and wrong in
two ways for a migration the old code cannot survive — the old task keeps serving against
the changed schema for the whole health window, and swarm's auto-rollback would revert to
an image that cannot read what just landed.

So the script asks the image what the migration would do (`hl db-plan`) and branches.
These tests drive it with fake `docker`/`sops`/`curl` on PATH — no swarm, no database —
and assert the ORDER, because the ordering is the whole point: quiesce must happen BEFORE
the dump, or the dump is not a restore point.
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
    """A throwaway hl-ops root plus fakes for everything that leaves the process."""
    repo = tmp_path / "hl-ops"
    (repo / "bin").mkdir(parents=True)
    for name in ("deploy.sh", "_pgenv.sh"):
        shutil.copy(ROOT / "bin" / name, repo / "bin" / name)
    (repo / "base.toml").write_text('[fleet]\ndomain = "example.test"\n', encoding="utf-8")
    org_dir = repo / "orgs" / "probe"
    org_dir.mkdir(parents=True)
    (org_dir / "config.toml").write_text("[deploy]\n", encoding="utf-8")
    (org_dir / "secrets.enc").write_text("# enc\n", encoding="utf-8")

    calls = tmp_path / "calls.log"
    calls.write_text("", encoding="utf-8")
    dump = tmp_path / "probe-backup.dump"
    dump.write_text("x", encoding="utf-8")

    # Stubs for the neighbours deploy.sh shells out to. Each logs, none does any work:
    # this test is about deploy.sh's decisions, not about what its neighbours do.
    for name in ("embedder.sh", "secrets.sh"):
        _exe(repo / "bin" / name, '#!/usr/bin/env bash\necho "stub $0 $*" >> "$CALLS"\n')
    _exe(repo / "bin" / "db-backup.sh", f'''#!/usr/bin/env bash
echo "backup $*" >> "$CALLS"
echo "backing up $1 -> {dump}"
echo "backed up $1: {dump} (1MiB, head abc123)"
''')

    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    _exe(bindir / "sops", '#!/usr/bin/env bash\nprintf "pg_password=hunter2\\n"\n')
    # The smoke loop is 30 tries five seconds apart. Real time is not what is under test.
    _exe(bindir / "sleep", "#!/usr/bin/env bash\nexit 0\n")
    # macOS has no GNU timeout; the production manager does. Keep the EXIT-trap recovery
    # path under test by executing the wrapped command immediately.
    _exe(bindir / "timeout", "#!/usr/bin/env bash\nshift\nexec \"$@\"\n")
    _exe(bindir / "curl", '#!/usr/bin/env bash\nexit "${FAKE_SMOKE_RC:-0}"\n')
    _exe(bindir / "docker", '''#!/usr/bin/env bash
set -u
echo "docker $*" >> "$CALLS"
case "$1 ${2:-}" in
  "secret ls") echo "probe_pg_password" ;;
  "service inspect")
      [[ "${FAKE_SERVICE_EXISTS:-1}" == "1" ]] || exit 1
      # deploy.sh asks this twice with different formats: once for the image, once for
      # the replica count it has to put back.
      if [[ "$*" == *Replicas* ]]; then echo "${FAKE_REPLICAS:-1}"
      else echo "ghcr.io/x/hidden-layer:probe-old"; fi ;;
  "service scale") ;;
  "stack deploy") cat > /dev/null; exit "${FAKE_STACK_RC:-0}" ;;
  "run --rm")
      if [[ "$*" == *"bin/render.py"* ]]; then
        printf '%s' '{"services":{"core":{"environment":{"HL_PG_HOST":"pg","HL_PG_PORT":"5432","HL_PG_DBNAME":"hl_probe","HL_PG_USER":"probe"}}}}'
      elif [[ "$*" == *" db-plan"* ]]; then
        # A tag built before this change has NEITHER command. Typer answers an unknown
        # one with a usage block on stderr and exit 2 — the same for db-check below.
        [[ "${FAKE_LEGACY_IMAGE:-0}" == "1" ]] && {
          echo "Usage: hl [OPTIONS] COMMAND [ARGS]..."
          echo "Error: No such command 'db-plan'." >&2; exit 2; }
        [[ -n "${FAKE_PLAN_RAW:-}" ]] && { echo "$FAKE_PLAN_RAW"; exit "${FAKE_PLAN_RC:-0}"; }
        echo "pending=${FAKE_PENDING:-0} downtime=${FAKE_DOWNTIME:-0} head=c8c0"
      elif [[ "$*" == *" db-check"* ]]; then
        [[ "${FAKE_LEGACY_IMAGE:-0}" == "1" ]] && {
          echo "Usage: hl [OPTIONS] COMMAND [ARGS]..."
          echo "Error: No such command 'db-check'." >&2; exit 2; }
        if grep -q -- "--entrypoint alembic" "$CALLS"; then
          echo "clean"; exit 0
        fi
        echo "${FAKE_CHECK_OUT:-db-check says}"; exit "${FAKE_CHECK_RC:-0}"
      elif [[ "$*" == *" db-upgrade"* ]]; then
        echo "upgraded"; exit "${FAKE_UPGRADE_RC:-0}"
      fi ;;
esac
exit 0
''')

    def run(**env):
        done = subprocess.run(
            ["bash", str(repo / "bin" / "deploy.sh"), "probe", "ghcr.io/x/hidden-layer:probe-new"],
            cwd=repo, capture_output=True, text=True,
            env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}",
                 "CALLS": str(calls), **{k: str(v) for k, v in env.items()}},
        )
        return done, calls.read_text(encoding="utf-8")

    return run


def _order(log: str, *needles: str) -> list[int]:
    """Line index of each needle's first appearance; -1 when it never appears."""
    lines = log.splitlines()
    return [next((i for i, ln in enumerate(lines) if needle in ln), -1)
            for needle in needles]


def test_nothing_pending_takes_the_old_path_untouched(rig):
    """The overwhelmingly common deploy. It must not dump, must not scale anything, and
    must not have grown a single extra second — a backup on every code-only deploy would
    be minutes of pg_dump for nothing, fifteen times a day."""
    done, log = rig(FAKE_PENDING=0)
    assert done.returncode == 0, done.stderr
    assert "backup " not in log
    assert "service scale" not in log
    assert "db-check" not in log
    assert "stack deploy" in log


def test_a_compatible_migration_dumps_but_does_not_take_the_org_down(rig):
    """Expand-only: the old code keeps serving happily across the migration, so the org
    stays up and the roll stays start-first. The dump is taken anyway — it costs one
    pg_dump and it is the only thing standing between a bad migration and a rebuild."""
    done, log = rig(FAKE_PENDING=3, FAKE_DOWNTIME=0)
    assert done.returncode == 0, done.stderr
    assert "backup probe" in log
    assert "service scale" not in log
    check, backup, upgrade = _order(log, "db-check", "backup probe", "db-upgrade")
    assert check < backup < upgrade, log


def test_a_downtime_migration_quiesces_BEFORE_it_dumps(rig):
    """The ordering this whole change exists for.

    Scaling to zero first does two things at once: the old image never runs against the
    new schema (it is not running at all), and the database stops taking writes, which is
    what makes the dump an actual restore point. Dump first and the old task keeps writing
    for the length of the migration — restoring that dump would silently discard exactly
    the writes made during the window the operator is worried about."""
    done, log = rig(FAKE_PENDING=8, FAKE_DOWNTIME=1)
    assert done.returncode == 0, done.stderr
    check, scale, backup, upgrade, deploy = _order(
        log, "db-check", "service scale probe_core=0", "backup probe", "db-upgrade",
        "stack deploy")
    assert -1 not in (check, scale, backup, upgrade, deploy), log
    assert check < scale < backup < upgrade < deploy, log


def test_a_downtime_migration_renders_with_rollback_disabled(rig):
    """Auto-rollback would put the previous image in front of the migrated schema. The
    spec is re-rendered with HL_DEPLOY_NO_ROLLBACK=1 rather than the org's config being
    edited, so there is nothing to remember to revert after the rollout."""
    _, log = rig(FAKE_PENDING=8, FAKE_DOWNTIME=1)
    renders = [ln for ln in log.splitlines() if "bin/render.py" in ln]
    assert len(renders) == 2, renders          # once for the plan, once for the roll
    assert "HL_DEPLOY_NO_ROLLBACK=1" in renders[1]
    assert "HL_DEPLOY_NO_ROLLBACK" not in renders[0]


def test_a_store_ahead_of_the_baseline_stops_before_anything_is_touched(rig):
    """#557's shape. db-check fails => no dump, no scale, no migration, and above all no
    roll: the whole point is to stop while the org is still running fine."""
    done, log = rig(FAKE_PENDING=8, FAKE_DOWNTIME=1, FAKE_CHECK_RC=1)
    assert done.returncode != 0
    assert "service scale" not in log
    assert "backup " not in log
    assert "db-upgrade" not in log
    assert "stack deploy" not in log


def test_an_exact_store_bound_baseline_override_takes_the_protected_downtime_path(rig):
    """The escape hatch is not a weaker deploy path. It still checks the catalog finding,
    quiesces before the backup, runs one bare-Alembic invocation, verifies the resulting
    head, and only then rolls the candidate with rollback disabled."""
    tables = "realtime_hangup_outbox,realtime_tool_calls,realtime_turn_outbox,realtime_voice_sessions"
    check = (
        "probe: AHEAD OF BASELINE — 4 table(s) the baseline cannot account for: "
        + tables.replace(",", ", ")
    )
    done, log = rig(
        FAKE_PENDING=10, FAKE_DOWNTIME=1, FAKE_CHECK_RC=1,
        FAKE_CHECK_OUT=check, HL_BASELINE_ALLOW_AHEAD=1,
        HL_BASELINE_ALLOW_AHEAD_ORG="probe", HL_EXPECTED_AHEAD_TABLES=tables,
    )
    assert done.returncode == 0, done.stderr + done.stdout
    check_i, down_i, backup_i, migrate_i, deploy_i = _order(
        log, "db-check", "service scale probe_core=0", "backup probe",
        "--entrypoint alembic", "stack deploy")
    assert -1 not in (check_i, down_i, backup_i, migrate_i, deploy_i), log
    assert check_i < down_i < backup_i < migrate_i < deploy_i, log
    assert "baseline_allow_ahead=1" in log
    renders = [ln for ln in log.splitlines() if "bin/render.py" in ln]
    assert "HL_DEPLOY_NO_ROLLBACK=1" in renders[-1]


def test_baseline_override_refuses_a_different_catalog_finding(rig):
    expected = "realtime_voice_sessions"
    observed = "realtime_hangup_outbox,realtime_voice_sessions"
    check = (
        "probe: AHEAD OF BASELINE — 2 table(s) the baseline cannot account for: "
        + observed.replace(",", ", ") + "."
    )
    done, log = rig(
        FAKE_PENDING=10, FAKE_DOWNTIME=1, FAKE_CHECK_RC=1,
        FAKE_CHECK_OUT=check, HL_BASELINE_ALLOW_AHEAD=1,
        HL_BASELINE_ALLOW_AHEAD_ORG="probe", HL_EXPECTED_AHEAD_TABLES=expected,
    )
    assert done.returncode != 0
    assert "expected 'realtime_voice_sessions'" in done.stderr
    assert "service scale" not in log
    assert "backup " not in log
    assert "--entrypoint alembic" not in log
    assert "stack deploy" not in log


def test_baseline_override_refuses_when_not_bound_to_this_org(rig):
    done, log = rig(
        HL_BASELINE_ALLOW_AHEAD=1, HL_BASELINE_ALLOW_AHEAD_ORG="another-org",
        HL_EXPECTED_AHEAD_TABLES="realtime_voice_sessions",
    )
    assert done.returncode != 0
    assert "must equal 'probe'" in done.stderr
    assert log == ""


def test_baseline_override_accepts_the_workflow_boolean_spelling(rig):
    done, log = rig(
        HL_BASELINE_ALLOW_AHEAD="true", HL_BASELINE_ALLOW_AHEAD_ORG="another-org",
        HL_EXPECTED_AHEAD_TABLES="realtime_voice_sessions",
    )
    assert done.returncode != 0
    assert "must equal 'probe'" in done.stderr
    assert log == ""


def test_baseline_override_rejects_an_ambiguous_boolean_value(rig):
    done, log = rig(HL_BASELINE_ALLOW_AHEAD="yes")
    assert done.returncode != 0
    assert "must be 0/1 or false/true" in done.stderr
    assert log == ""


def test_a_failed_migration_says_the_store_is_unchanged(rig):
    """The upgrade runs in ONE transaction, so a migration that raises leaves the store
    byte-identical. Saying so matters: the next operator's instinct on a failed migration
    is to reach for the restore, which here would REPLACE a database that never moved."""
    done, _ = rig(FAKE_PENDING=3, FAKE_DOWNTIME=0, FAKE_UPGRADE_RC=1)
    assert done.returncode != 0
    assert "store is unchanged" in done.stderr


def test_a_quiesced_org_is_PUT_BACK_when_nothing_was_migrated(rig):
    """An org scaled to zero and then failed out of before the schema moved must come back
    BY ITSELF, not by an operator reading stderr.

    A failed migration is one transaction, so the store is byte-identical to the one the
    running image was already serving — the same reasoning the message above states. A dump
    that could not be written is the same case, and on 2026-09-02 it was the real one: a
    backup DIRECTORY the CD user had no permission to create left sandbox down. A hint is
    not a recovery."""
    done, log = rig(FAKE_PENDING=8, FAKE_DOWNTIME=1, FAKE_UPGRADE_RC=1)
    assert done.returncode != 0
    down, back = _order(log, "service scale probe_core=0", "service scale probe_core=1")
    assert down != -1, "it never quiesced, so this test proves nothing"
    assert back > down, f"quiesced and left there:\n{log}"
    assert "restoring probe" in done.stderr


def test_the_restore_puts_back_the_replica_count_it_found(rig):
    """Every org runs one core today, so a hardcoded 1 would be right by accident."""
    done, log = rig(FAKE_PENDING=8, FAKE_DOWNTIME=1, FAKE_UPGRADE_RC=1, FAKE_REPLICAS=3)
    assert done.returncode != 0
    assert "service scale probe_core=3" in log, log


def test_a_quiesced_org_is_NOT_put_back_once_the_schema_has_moved(rig):
    """The other half, and it is not symmetric. Once the migration has succeeded the
    previous image cannot read what just landed — which is precisely why the downtime path
    renders with swarm's auto-rollback disabled. Putting it back would park an old task in
    front of a new schema, so here the hint really is all there is."""
    done, log = rig(FAKE_PENDING=8, FAKE_DOWNTIME=1, FAKE_STACK_RC=1)
    assert done.returncode != 0
    assert "service scale probe_core=1" not in log, "it restored an image that cannot serve the schema"
    assert "scaled to 0" in done.stderr
    assert "Roll FORWARD" in done.stderr


def test_a_failed_smoke_after_a_downtime_migration_offers_the_dump(rig):
    """Swarm is NOT rolling this one back — deliberately. The card and the log have to say
    what the operator's actual options are, and where the dump is."""
    done, _ = rig(FAKE_PENDING=8, FAKE_DOWNTIME=1, FAKE_SMOKE_RC=7)
    assert done.returncode != 0
    assert "Auto-rollback is off" in done.stderr
    assert "bin/db-restore.sh probe" in done.stderr


def test_an_image_without_the_new_commands_still_deploys_the_old_way(rig):
    """deploy.sh deploys arbitrary tags, including every tag built before this change —
    and including the rollback an operator reaches for when something has already gone
    wrong. Such an image has NEITHER db-plan NOR db-check, and "cannot answer" must not
    be read as "answered badly": treating the missing preflight as a failure would make
    this script refuse to deploy the entire back catalogue.

    It still takes a dump. An unconditional migration with a backup is strictly better
    than the unconditional migration this path used to be."""
    done, log = rig(FAKE_LEGACY_IMAGE=1)
    assert done.returncode == 0, done.stderr + done.stdout
    assert "preflight skipped" in done.stdout
    assert "backup probe" in log
    assert "db-upgrade" in log
    assert "service scale" not in log
    assert "stack deploy" in log


def test_an_unparseable_plan_stops_the_deploy(rig):
    """A store holding a revision this image does not ship makes db-plan raise. That is
    fail-closed on purpose — it is exactly the 'which track is this database on' question
    nobody wants answered by a migration."""
    done, log = rig(FAKE_PLAN_RAW="ProgrammingError: could not locate revision '0020'",
                    FAKE_PLAN_RC=1)
    assert done.returncode != 0
    assert "could not plan the migration" in done.stderr
    assert "stack deploy" not in log
