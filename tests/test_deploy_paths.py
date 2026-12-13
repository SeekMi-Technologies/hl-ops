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
    for name in ("deploy.sh", "_pgenv.sh", "_blob.sh", "_flock.sh", "_disk.sh"):
        shutil.copy(ROOT / "bin" / name, repo / "bin" / name)
    (repo / "base.toml").write_text(
        '[fleet]\ndomain = "example.test"\nembedder_image = "ghcr.io/probe/hl:pinned"\n',
        encoding="utf-8",
    )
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
    for name in ("embedder.sh", "secrets.sh", "github-edge-token.sh"):
        _exe(repo / "bin" / name, '#!/usr/bin/env bash\necho "stub $0 $*" >> "$CALLS"\n'
             'if [[ "${1:-}" == shared-live ]]; then exit "${FAKE_SHARED_LIVE_RC:-0}"; fi\n')
    # Run by `python3` on the fleet-bot path, so the stub is Python too.
    _exe(repo / "bin" / "blobstore.py", '''import os, sys
with open(os.environ["CALLS"], "a") as fh:
    fh.write("blobstore " + " ".join(sys.argv[1:]) + "\\n")
sys.exit(int(os.environ.get("FAKE_ENSURE_RC", "0")))
''')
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
    # bin/_disk.sh reads the free space of / — a test decides it, not the CI runner's disk.
    _exe(bindir / "df", '#!/usr/bin/env bash\necho "Filesystem 1024-blocks Used Available"\n'
         'echo "/dev/fake 41943040 1 ${FAKE_DF_AVAIL_KB:-20971520}"\n')
    _exe(bindir / "curl", '''#!/usr/bin/env bash
echo "curl $*" >> "$CALLS"
if [[ "$*" == *login-options* ]]; then
  n=$(( $(cat "$ROLL_COUNT.login" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$ROLL_COUNT.login"
  IFS=, read -ra codes <<< "${FAKE_LOGIN_CODES:-404}"
  printf '%s' "${codes[$(( n <= ${#codes[@]} ? n - 1 : ${#codes[@]} - 1 ))]}"
fi
exit "${FAKE_SMOKE_RC:-0}"
''')
    _exe(bindir / "docker", '''#!/usr/bin/env bash
set -u
echo "docker $*" >> "$CALLS"
case "$1 ${2:-}" in
  "secret ls") echo "probe_pg_password" ;;
  # The org's blob keys: present unless a test says this org has no bucket yet.
  "secret inspect") [[ "${FAKE_BLOB_SECRET:-1}" == "1" ]] || exit 1 ;;
  "ps -q") echo "${FAKE_FLEETBOT:-}" ;;
  # Images earlier deploys left behind: one stale, this deploy's own, the pinned embedder.
  # Plus a digest-pulled one (no tag, so `<none>`) that another org's core may be running.
  "image ls") printf '%s\n' "ghcr.io/x/hidden-layer:probe-stale aaa" \
      "ghcr.io/x/hidden-layer:probe-new bbb" "ghcr.io/probe/hl:pinned ccc" \
      "ghcr.io/x/hidden-layer:<none> ddd" ;;
  "image inspect") [[ "$*" == *"@sha256:ddd"* ]] && echo ddd ;;
  # Other services in the swarm (empty unless a test sets them).
  "service ls") echo "${FAKE_SERVICE_IDS:-}" ;;
  "cp "*) exit "${FAKE_CP_RC:-0}" ;;
  "exec -e") exit "${FAKE_ENSURE_RC:-0}" ;;
  "service inspect")
      # _disk.sh asking which images the swarm's services run (spec image, digest included).
      if [[ -n "${FAKE_SERVICE_IDS:-}" && "$*" == *"ContainerSpec.Image}}" ]]; then
        echo "${FAKE_SERVICE_IMAGE:-}"; exit 0; fi
      [[ "${FAKE_SERVICE_EXISTS:-1}" == "1" ]] || exit 1
      [[ "$*" == *probe_webui* && "${FAKE_WEBUI_EXISTS:-1}" != "1" ]] && exit 1
      # deploy.sh asks this twice with different formats: once for the image, once for
      # the replica count it has to put back.
      if [[ "$*" == *Replicas* ]]; then echo "${FAKE_REPLICAS:-1}"
      elif [[ "$*" == *ContainerSpec.Image* ]]; then
        cat "$ROLL_STATE" 2>/dev/null || echo "ghcr.io/x/hidden-layer:probe-old|"
      else echo "ghcr.io/x/hidden-layer:probe-old"; fi ;;
  "service ps")
      [[ -s "$ROLL_STATE" && "$(cat "$ROLL_STATE")" != *"|completed" ]] \
        && echo "ghcr.io/x/hidden-layer:probe-new@sha256:abc|${FAKE_TASK_ERROR:-failed to copy: read tcp [::1]:1->[::2]:443: read: connection reset by peer}" ;;
  "service scale") ;;
  "stack deploy")
      cat > /dev/null
      # FAKE_ROLLS: what swarm does with each successive roll — ok, rollback or paused.
      n=$(( $(cat "$ROLL_COUNT" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$ROLL_COUNT"
      IFS=, read -ra rolls <<< "${FAKE_ROLLS:-ok}"
      case "${rolls[$(( n <= ${#rolls[@]} ? n - 1 : ${#rolls[@]} - 1 ))]}" in
        ok) echo "ghcr.io/x/hidden-layer:probe-new@sha256:abc|completed" > "$ROLL_STATE" ;;
        rollback) echo "ghcr.io/x/hidden-layer:probe-old@sha256:def|rollback_completed" > "$ROLL_STATE" ;;
        paused) echo "ghcr.io/x/hidden-layer:probe-new@sha256:abc|paused" > "$ROLL_STATE" ;;
      esac
      [[ "$*" == *"--detach=true"* ]] && exit "${FAKE_WEBUI_ROLL_RC:-0}"
      exit "${FAKE_STACK_RC:-0}" ;;
  "run --rm")
      if [[ "$*" == *"bin/live_secret.py"* ]]; then
        echo "${FAKE_LIVE_SECRET:-realtime_api_key}"; exit "${FAKE_LIVE_SECRET_RC:-0}"
      elif [[ "$*" == *"bin/render.py"* && "$*" == *"HL_WEBUI_CORE_OK=1"* && "${FAKE_FLEET_WEBUI:-0}" == "1" ]]; then
        printf '%s' '{"services":{"core":{"environment":{"HL_PG_HOST":"pg","HL_PG_PORT":"5432","HL_PG_DBNAME":"hl_probe","HL_PG_USER":"probe"}},"webui": {"image":"w"}}}'
      elif [[ "$*" == *"bin/render.py"* ]]; then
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
        echo "db-check says"; exit "${FAKE_CHECK_RC:-0}"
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
            # No operator's CONTABO_* may leak in from the shell running the tests.
            env={**{k: v for k, v in os.environ.items() if not k.startswith("CONTABO_")},
                 "PATH": f"{bindir}:{os.environ['PATH']}",
                 "CALLS": str(calls), "ROLL_STATE": str(tmp_path / "roll.state"),
                 "HL_FLEET_LOCK_DIR": str(tmp_path),
                 "HL_APP_IMAGE_REPO": "ghcr.io/x/hidden-layer",
                 "ROLL_COUNT": str(tmp_path / "roll.count"),
                 **{k: str(v) for k, v in env.items()}},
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


def test_existing_org_adopts_shared_live_before_enumeration_and_render(rig):
    done, log = rig()
    assert done.returncode == 0, done.stderr
    ensure, listing, render = _order(
        log, "secrets.sh shared-live realtime_api_key", "docker secret ls", "bin/render.py")
    assert 0 <= ensure < listing < render, log
    assert "secrets.sh shared\n" not in log


def test_deploy_creates_the_live_secret_the_org_is_configured_for(rig):
    done, log = rig(FAKE_LIVE_SECRET="realtime_api_key_20261212")
    assert done.returncode == 0, done.stderr
    asked, ensure = _order(log, "bin/live_secret.py probe",
                           "secrets.sh shared-live realtime_api_key_20261212")
    assert 0 <= asked < ensure, log


def test_an_unresolvable_live_secret_name_stops_the_deploy_before_anything_rolls(rig):
    done, log = rig(FAKE_LIVE_SECRET_RC="1")
    assert done.returncode != 0
    assert "secrets.sh shared-live" not in log and "stack deploy" not in log


def test_shared_live_materialization_failure_stops_before_schema_and_roll(rig):
    done, log = rig(FAKE_SHARED_LIVE_RC=2)
    assert done.returncode == 2
    assert "secret ls" not in log
    assert "db-plan" not in log
    assert "stack deploy" not in log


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


def test_the_shared_embedder_gets_the_fleet_pin_not_this_org_s_tag(rig):
    """The regression that made the fleet-wide sidecar flap.

    deploy.sh used to hand bin/embedder.sh "$IMAGE_TAG" — the tag of whichever org happened to
    be deploying. Every org carries a different tag, so the ONE embedder every org's memory
    calls go through was re-imaged and stop-first rolled on every deploy, and its version was
    whatever org went last (a sandbox deploy off a feature branch put that branch in front of
    the whole fleet). An org deploy must not touch shared infrastructure.
    """
    done, log = rig(FAKE_PENDING=0)
    assert done.returncode == 0, done.stderr
    embedder_calls = [ln for ln in log.splitlines() if "embedder.sh" in ln]
    assert embedder_calls, log
    assert all("ghcr.io/probe/hl:pinned" in ln for ln in embedder_calls), embedder_calls
    assert not any("probe-new" in ln for ln in embedder_calls), embedder_calls


def test_a_missing_embedder_pin_stops_the_deploy_rather_than_guessing(rig, tmp_path):
    """Fail closed. Falling back to the org's own tag is exactly the old bug, and it is silent:
    the deploy goes green while the shared sidecar quietly moves to this org's image."""
    repo = tmp_path / "hl-ops"
    (repo / "base.toml").write_text('[fleet]\ndomain = "example.test"\n', encoding="utf-8")
    done, log = rig(FAKE_PENDING=0)
    assert done.returncode != 0
    assert "embedder_image" in done.stderr
    assert "stack deploy" not in log


# --- The artifact blob store. An org provisioned before it existed only ever comes back
# through deploy.sh, so this is where it gets its bucket — on BOTH deploy paths (fleet bot
# with CONTABO_* in env; CD over SSH on the host, which has neither creds nor boto3), and
# fail-closed: an org that cannot get its bucket stops before anything moves.

def test_an_org_with_blob_keys_never_calls_contabo(rig):
    done, log = rig(CONTABO_CLIENT_ID="cid")
    assert done.returncode == 0, done.stderr
    assert "blobstore ensure" not in log
    assert "docker exec" not in log


def test_the_fleet_bot_path_ensures_the_bucket_before_render_and_roll(rig):
    done, log = rig(FAKE_BLOB_SECRET=0, CONTABO_CLIENT_ID="cid")
    assert done.returncode == 0, done.stderr
    ensure, listed, render, roll = _order(log, "blobstore ensure probe", "docker secret ls",
                                          "bin/render.py", "docker stack deploy")
    assert -1 < ensure < listed < render < roll, "render must see the keys just created"
    assert "docker exec" not in log


def test_the_cd_path_runs_the_ensure_inside_the_fleet_bot(rig):
    done, log = rig(FAKE_BLOB_SECRET=0, FAKE_FLEETBOT="bot123")
    assert done.returncode == 0, done.stderr
    assert "blobstore ensure" not in log, "the host's python must never run blobstore.py"
    exec_line = next(ln for ln in log.splitlines() if ln.startswith("docker exec"))
    assert "CONTABO_ENV_FILE=/run/secrets/fleetbot_contabo_env" in exec_line
    assert exec_line.endswith("bot123 python3 /tmp/hl-blobstore.py ensure probe")
    # The deploy's own copy of the script, not whatever the bot's checkout holds.
    cp_at, exec_at, roll = _order(log, "/bin/blobstore.py bot123:/tmp/hl-blobstore.py",
                                  "docker exec", "docker stack deploy")
    assert -1 < cp_at < exec_at < roll


@pytest.mark.parametrize("env", [
    {"CONTABO_CLIENT_ID": "cid", "FAKE_ENSURE_RC": 1},
    {"FAKE_FLEETBOT": "bot123", "FAKE_ENSURE_RC": 1},
    {"FAKE_FLEETBOT": "bot123", "FAKE_CP_RC": 1},
    {},
], ids=["contabo-fails", "ensure-via-bot-fails", "copy-into-bot-fails", "nowhere-to-run-it"])
def test_no_bucket_stops_the_deploy_before_anything_moves(rig, env):
    done, log = rig(FAKE_BLOB_SECRET=0, FAKE_PENDING=1, **env)
    assert done.returncode != 0
    assert "blob store for probe" in done.stderr
    for untouched in ("db-plan", "db-upgrade", "service scale", "stack deploy", "backup "):
        assert untouched not in log, untouched


def test_a_roll_swarm_reverted_over_a_failed_pull_is_rolled_again(rig):
    """2026-10-08: the node's ghcr pull dropped mid-layer, swarm rolled back to the previous
    task, `stack deploy` exited 0 and the smoke passed against the OLD image. A pull that
    never landed is not a verdict on the image, so the roll is retried."""
    done, log = rig(FAKE_ROLLS="rollback,ok")
    assert done.returncode == 0, done.stderr
    assert log.count("stack deploy") == 2, log
    assert "rolling again" in done.stderr
    assert "curl " in log


def test_a_roll_that_never_lands_fails_instead_of_smoking_the_old_image(rig):
    done, log = rig(FAKE_ROLLS="rollback")
    assert done.returncode != 0
    assert log.count("stack deploy") == 3, log
    assert "not ghcr.io/x/hidden-layer:probe-new" in done.stderr
    assert "curl " not in log, "the smoke ran against the image swarm reverted to"


def test_a_roll_reverted_by_the_image_itself_is_not_retried(rig):
    """The new task started and failed its health check: rolling again would only repeat it."""
    done, log = rig(FAKE_ROLLS="rollback", FAKE_TASK_ERROR="task: non-zero exit (1)")
    assert done.returncode != 0
    assert log.count("stack deploy") == 1, log
    assert "curl " not in log


def test_a_paused_downtime_roll_fails_with_the_roll_forward_hint(rig):
    """Rollback is off on the downtime path, so a failed pull PAUSES the update with the new
    spec still in place. That is a human's call, not a retry."""
    done, log = rig(FAKE_PENDING=8, FAKE_DOWNTIME=1, FAKE_ROLLS="paused")
    assert done.returncode != 0
    assert log.count("stack deploy") == 1, log
    assert "roll FORWARD" in done.stderr
    assert "bin/db-restore.sh probe" in done.stderr


def test_stale_app_images_are_pruned_but_not_this_deploys_or_the_embedders(rig):
    """Every deploy runs the org image on the manager; 28 of them once filled the root disk
    and took shared Postgres down for the whole fleet (2026-10-16)."""
    done, log = rig()
    assert done.returncode == 0, done.stderr
    assert "docker image rm ghcr.io/x/hidden-layer:probe-stale" in log
    assert "docker image rm ghcr.io/x/hidden-layer:probe-new" not in log
    assert "docker image rm ghcr.io/probe/hl:pinned" not in log
    prune, render = _order(log, "docker image rm", "bin/render.py")
    assert prune < render


def test_an_image_another_orgs_service_runs_is_kept_even_without_a_tag(rig):
    """Digest-pulled images list as `<none>`. Matching keeps by name used to delete them —
    including the image the next org's deploy was about to run, so every org re-pulled."""
    done, log = rig(FAKE_SERVICE_IDS="svc1",
                    FAKE_SERVICE_IMAGE="ghcr.io/x/hidden-layer:other@sha256:ddd")
    assert done.returncode == 0, done.stderr
    assert "docker image rm ddd" not in log
    assert "docker image rm ghcr.io/x/hidden-layer:probe-stale" in log


def test_an_untagged_image_no_service_runs_is_still_pruned(rig):
    done, log = rig()
    assert done.returncode == 0, done.stderr
    assert "docker image rm ddd" in log


def test_a_near_full_disk_stops_the_deploy_before_it_pulls(rig):
    done, log = rig(FAKE_DF_AVAIL_KB=1024 * 1024)  # 1 GiB free
    assert done.returncode == 1
    assert "refusing to pull" in done.stderr
    assert "bin/render.py" not in log
    assert "stack deploy" not in log


def test_a_new_org_gets_the_fleet_webui_in_its_first_deploy(rig):
    done, log = rig(FAKE_WEBUI_EXISTS=0, FAKE_FLEET_WEBUI=1, FAKE_LOGIN_CODES="404,200")
    assert done.returncode == 0, done.stderr
    assert "webui attached" in done.stdout
    renders = [ln for ln in log.splitlines() if "bin/render.py" in ln]
    assert "HL_WEBUI_CORE_OK=0" in renders[0] and "HL_WEBUI_CORE_OK=1" in renders[-1]
    assert log.count("stack deploy") == 2


def test_an_org_already_running_the_webui_rolls_once(rig):
    done, log = rig(FAKE_FLEET_WEBUI=1)
    assert done.returncode == 0, done.stderr
    assert log.count("stack deploy") == 1
    assert "login-options" not in log


def test_a_core_without_the_console_route_stays_without_the_webui(rig):
    done, log = rig(FAKE_WEBUI_EXISTS=0, FAKE_FLEET_WEBUI=1, FAKE_LOGIN_CODES="404")
    assert done.returncode == 0, done.stderr
    assert log.count("stack deploy") == 1
    assert "webui attached" not in done.stdout


def test_a_failed_webui_attach_does_not_fail_a_healthy_deploy(rig):
    done, log = rig(FAKE_WEBUI_EXISTS=0, FAKE_FLEET_WEBUI=1, FAKE_LOGIN_CODES="404,200",
                    FAKE_SMOKE_RC=0, FAKE_ROLLS="ok,ok", FAKE_WEBUI_ROLL_RC=1)
    assert done.returncode == 0, done.stderr
    assert "webui roll failed" in done.stderr
