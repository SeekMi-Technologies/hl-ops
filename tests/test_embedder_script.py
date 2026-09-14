"""What bin/embedder.sh does to the ONE embedding service the whole fleet shares.

Every org core reaches memory through `http://embedder:8100/v1`, so this service being down
is 13 orgs being down, and it has gone down two different ways:

  * it ROLLED, several times a day. bin/deploy.sh called this script on every org deploy
    passing that org's image tag; every org has a different tag, so the shared sidecar was
    re-imaged every time, and `docker service update` was called unconditionally besides. The
    server builds its fastembed model at module import, so a stop-first roll serves nothing
    until the model is back.
  * it was KILLED. A single replica pinned to `node.hostname==$(hostname)` put it on the 1.87
    GiB manager, next to traefik, fleetbot, shared-postgres and the devboards — the last two
    invisible to swarm's scheduler. On 2026-09-01 the node global-OOM'd and the kernel picked
    the largest RSS, which is always this process (`constraint=CONSTRAINT_NONE ... global_oom`).

So: one task per LABELLED shared-services node (`global` mode), no host publish, and an update
that is a genuine no-op when nothing changed. These tests drive the script with a fake `docker`
on PATH and assert on the command log.
"""
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
IMAGE = "ghcr.io/x/hidden-layer:pinned"


def _exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def rig(tmp_path):
    """Run bin/embedder.sh against a fake swarm whose answers the test dictates."""
    repo = tmp_path / "hl-ops"
    (repo / "bin").mkdir(parents=True)
    shutil.copy(ROOT / "bin" / "embedder.sh", repo / "bin" / "embedder.sh")

    calls = tmp_path / "calls.log"
    calls.write_text("", encoding="utf-8")

    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    # The service's existence/mode lives in a FILE, not an env var: `--recreate` re-execs the
    # script after `docker service rm`, and a variable set inside the stub would not survive
    # into that new process — the test would then assert against a service that "still exists".
    state = tmp_path / "service.state"
    _exe(bindir / "docker", '''#!/usr/bin/env bash
set -u
echo "docker $*" >> "$CALLS"
mode="$(cat "$FAKE_STATE" 2>/dev/null || true)"
case "$1 ${2:-}" in
  "network inspect") exit 0 ;;
  "node ls") [[ -n "${FAKE_LABELLED_NODES-box3}" ]] && echo "${FAKE_LABELLED_NODES-box3}" ;;
  "service inspect")
      [[ -n "$mode" ]] || exit 1
      case "$*" in
        *"Spec.Mode.Global"*)   echo "$mode" ;;
        *"hl.embedder.spec"*)   echo "${FAKE_SPEC:-stale}" ;;
        *"Placement.Constraints"*) printf '%s\\n' ${FAKE_CONSTRAINTS:-node.hostname==manager} ;;
        *"Endpoint.Ports"*)     echo "${FAKE_PORTS:-[]}" ;;
        *) echo "{}" ;;
      esac ;;
  "service create") echo global > "$FAKE_STATE" ;;
  "service update") ;;
  "service rm") : > "$FAKE_STATE" ;;
esac
exit 0
''')

    def run(*args, service="", **env):
        """One invocation against a fleet where the service is absent ("") or in `service` mode."""
        state.write_text(service, encoding="utf-8")
        calls.write_text("", encoding="utf-8")  # each run asserts on its OWN calls
        done = subprocess.run(
            ["bash", str(repo / "bin" / "embedder.sh"), IMAGE, *args],
            cwd=repo, capture_output=True, text=True,
            env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}",
                 "CALLS": str(calls), "FAKE_STATE": str(state),
                 **{k: str(v) for k, v in env.items()}},
        )
        return done, calls.read_text(encoding="utf-8")

    return run


def _line(log: str, needle: str) -> str:
    return next((ln for ln in log.splitlines() if needle in ln), "")


def test_a_fresh_fleet_gets_one_task_per_labelled_node_and_no_host_port(rig):
    """`global` + a label is the whole placement story: no hostname, no replica count.

    The host publish is what forced the single pinned replica, and nothing used it — consumers
    resolve `embedder` over the hl-data overlay and the healthcheck's localhost:8100 is inside
    the container. Removing it is what makes more than one task possible at all.
    """
    done, log = rig(service="")
    assert done.returncode == 0, done.stderr
    create = _line(log, "service create")
    assert "--mode global" in create
    assert "--constraint node.labels.embedder==true" in create
    assert "--publish" not in create
    assert "node.hostname" not in create
    # 900M, not the old 1200M: 621 steady / 701 at model load, on a 1.87 GiB shared box.
    assert "--limit-memory 900M" in create and "--reserve-memory 700M" in create
    assert "--network hl-data" in create


def test_an_unchanged_spec_is_a_no_op_not_a_roll(rig):
    """The bug that made it flap. The old script ran `docker service update` every time it was
    called, and bin/deploy.sh called it on every org deploy — so a service shared by 13 orgs
    rolled for deploys that had nothing to do with it."""
    # A service whose fingerprint does not match what this run wants must converge...
    done, log = rig(service="global", FAKE_SPEC="stale")
    assert done.returncode == 0, done.stderr
    assert "service update" in log
    written = re.search(r"hl\.embedder\.spec=(\w+)", log)
    assert written, log

    # ...and running again against the fingerprint that roll just wrote must touch nothing.
    done, log = rig(service="global", FAKE_SPEC=written.group(1))
    assert done.returncode == 0, done.stderr
    assert "up to date" in done.stdout, done.stdout
    assert "service update" not in log, log


def test_an_unlabelled_fleet_fails_closed_instead_of_running_zero_tasks(rig):
    """A `global` service whose constraint matches nothing is not an error to swarm — it
    converges to ZERO tasks and reports 0/0, which reads like a healthy empty service while
    every org's memory calls fail."""
    done, log = rig(service="", FAKE_LABELLED_NODES="")
    assert done.returncode == 1
    assert "embedder=true" in done.stderr
    assert "docker node update --label-add" in done.stderr
    assert "service create" not in log


def test_a_replicated_service_is_reported_not_silently_rolled(rig):
    """Mode cannot be changed by `docker service update`, so the migration is rm + create —
    a real outage. That is an operator's call in a quiet window, not something to do in the
    middle of an unrelated org deploy, so the default leaves it running and CD stays green."""
    done, log = rig(service="replicated")
    assert done.returncode == 0, done.stderr
    assert "--recreate" in done.stderr
    assert "service rm" not in log
    assert "service update" not in log


def test_an_org_deploy_stays_green_before_any_node_is_labelled(rig):
    """The migration window: this change is merged, the service is still the old replicated
    one, and nobody has labelled a shared-services box yet. Every org deploy runs this script
    under `set -e`, so failing the label check here would fail EVERY org's deploy on a path
    that was only going to print the --recreate warning and touch nothing."""
    done, log = rig(service="replicated", FAKE_LABELLED_NODES="")
    assert done.returncode == 0, done.stderr
    assert "--recreate" in done.stderr
    assert "service rm" not in log and "service update" not in log


def test_recreate_refuses_to_remove_the_service_with_nowhere_to_put_it(rig):
    """The check has to come BEFORE `service rm`: removing the working replicated service and
    only then finding no labelled node would turn a short planned outage into an open one."""
    done, log = rig("--recreate", service="replicated", FAKE_LABELLED_NODES="")
    assert done.returncode == 1
    assert "docker node update --label-add" in done.stderr
    assert "service rm" not in log
    assert "service create" not in log


def test_an_unchanged_global_service_is_a_no_op_even_while_unlabelled(rig):
    """The no-op path does not reshape anything, so it has no reason to fail on labels."""
    _, first = rig(service="global", FAKE_SPEC="stale")
    spec = re.search(r"hl\.embedder\.spec=(\w+)", first)
    assert spec, first
    done, log = rig(service="global", FAKE_SPEC=spec.group(1), FAKE_LABELLED_NODES="")
    assert done.returncode == 0, done.stderr
    assert "up to date" in done.stdout
    assert "service update" not in log


def test_an_update_of_a_global_service_still_checks_for_labels(rig):
    done, log = rig(service="global", FAKE_SPEC="stale", FAKE_LABELLED_NODES="")
    assert done.returncode == 1
    assert "service update" not in log


def test_recreate_is_opt_in_and_rebuilds_it_as_global(rig):
    done, log = rig("--recreate", service="replicated")
    assert done.returncode == 0, done.stderr
    assert "service rm" in log
    assert "--mode global" in _line(log, "service create")


def test_an_update_drops_stale_constraints_rather_than_anding_onto_them(rig):
    """`--constraint-rm` matches by exact string. Naming only the constraint we want would
    leave the old `node.hostname==` pin ANDed alongside it — two constraints that both have to
    hold, which is how a service ends up scheduling nowhere at all."""
    done, log = rig(service="global", FAKE_SPEC="stale",
                    FAKE_CONSTRAINTS="node.hostname==iZrj91lk9f0by9emil1f68Z",
                    FAKE_PORTS='[{"PublishedPort":8100}]')
    assert done.returncode == 0, done.stderr
    update = _line(log, "service update")
    assert "--constraint-rm node.hostname==iZrj91lk9f0by9emil1f68Z" in update
    assert "--constraint-add node.labels.embedder==true" in update
    assert "--publish-rm 8100" in update
    assert "--update-order stop-first" in update
