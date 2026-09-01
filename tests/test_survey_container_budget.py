"""How many containers does a fleet survey start?

This is a correctness test wearing a performance costume. `schema all` started four
containers per org — render, db-heads, db-plan, db-check — and on the manager (1.8GB of
RAM, ~30s for a cold start of a 700MB image) that is half an hour for a read-only
question, with no progress card in the bot. Half an hour of silence is indistinguishable
from a hang, so people stop running it, and a survey nobody runs gates nothing.

The budget is the thing worth pinning: one render for the whole fleet, and one
`db-state` per org. One per org is the floor and not negotiable — a container is given
its own org's credentials and can see its own database only.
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
    for name in ("db-survey.sh", "db-inspect.sh", "_pgenv.sh"):
        shutil.copy(ROOT / "bin" / name, repo / "bin" / name)
    for org in ("alpha", "beta", "gamma"):
        (repo / "orgs" / org).mkdir(parents=True)
        (repo / "orgs" / org / "secrets.enc").write_text("# enc\n", encoding="utf-8")

    calls = tmp_path / "calls.log"
    calls.write_text("", encoding="utf-8")
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    _exe(bindir / "sops", '#!/usr/bin/env bash\nprintf "pg_password=hunter2\\n"\n')
    _exe(bindir / "docker", '''#!/usr/bin/env bash
set -u
echo "docker $*" >> "$CALLS"
case "$1 ${2:-}" in
  "service inspect") echo "ghcr.io/x/hl:running-tag" ;;
  "image inspect") exit "${FAKE_IMAGE_LOCAL:-1}" ;;   # 1 = not present locally
  "run --rm")
      if [[ "$*" == *"_render_pg_env.py"* ]]; then
        for o in alpha beta gamma; do
          echo "#org=$o"
          echo "HL_PG_HOST=pg"; echo "HL_PG_PORT=5432"
          echo "HL_PG_DBNAME=hl_$o"; echo "HL_PG_USER=$o"
        done
      elif [[ "$*" == *" db-state"* ]]; then
        [[ "${FAKE_HAS_DB_STATE:-1}" == "1" ]] || { echo "Error: No such command"; exit 2; }
        echo "applied=adb1"; echo "pending=8"; echo "downtime=1"
        echo "head=c8c0"; echo "ahead="
      elif [[ "$*" == *" db-heads"* ]]; then
        echo "applied:  adb1"; echo "expected: c8c0"
      elif [[ "$*" == *" db-plan"* ]]; then
        echo "pending=8 downtime=1 head=c8c0"
      elif [[ "$*" == *" db-check"* ]]; then
        echo "clean"
      fi ;;
esac
exit 0
''')

    def run(*args, **env):
        done = subprocess.run(
            ["bash", str(repo / "bin" / "db-survey.sh"), *args],
            cwd=repo, capture_output=True, text=True,
            env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}",
                 "CALLS": str(calls), **{k: str(v) for k, v in env.items()}},
        )
        return done, calls.read_text(encoding="utf-8")

    return run


def _count(log: str, needle: str) -> int:
    return sum(1 for line in log.splitlines() if needle in line)


def test_the_fleet_is_rendered_once_not_once_per_org(rig):
    """render.py needs a Python 3.11+ the box does not have, so it runs in the image —
    but the image contributes nothing else, and the script and config come from the
    mounted /ops. Paying a container start per org for that was pure overhead."""
    done, log = rig("all", "ghcr.io/x/hl:candidate")
    assert done.returncode == 0, done.stderr
    assert _count(log, "_render_pg_env.py") == 1, log


def test_one_db_state_container_per_org_and_nothing_else(rig):
    """One per org is the floor: a container only ever holds its own org's credentials."""
    done, log = rig("all", "ghcr.io/x/hl:candidate")
    assert done.returncode == 0, done.stderr
    assert _count(log, " db-state") == 3          # alpha, beta, gamma
    assert _count(log, " db-plan") == 0           # folded into db-state
    assert _count(log, " db-check") == 0
    # 3 orgs: 1 render + 3 db-state + 3 `image inspect` (era, no container started)
    assert _count(log, "run --rm") == 4, log


def test_an_image_without_db_state_still_answers(rig):
    """Tags built before db-state are still deployed — and are exactly the ones an
    operator inspects BECAUSE they are old. Falling back costs three containers again,
    which is the old cost, not a new failure."""
    done, log = rig("all", "ghcr.io/x/hl:candidate", FAKE_HAS_DB_STATE=0)
    assert done.returncode == 0, done.stderr
    assert "⚠️ DOWNTIME" in done.stdout
    assert _count(log, " db-plan") == 3
    assert _count(log, " db-check") == 3


def test_without_a_candidate_image_each_org_still_renders_for_itself(rig):
    """No single image to render the fleet with, so the batch cannot apply — the survey
    must still work, just at the old cost."""
    done, log = rig("all")
    assert done.returncode == 0, done.stderr
    assert _count(log, "_render_pg_env.py") == 0
    assert _count(log, "bin/render.py") == 3


def test_a_survey_still_reports_every_org(rig):
    """The point of the budget is a survey people actually run — it has to still answer."""
    done, _ = rig("all", "ghcr.io/x/hl:candidate")
    for org in ("alpha", "beta", "gamma"):
        assert org in done.stdout
    assert done.stdout.count("⚠️ DOWNTIME") == 3
