"""bin/slack-release.sh — an offboarded org never keeps a Slack workspace bound.

The core's own uninstall is best effort (old image, dead core); the route-db fallback is
not, because a route left active blocks every other org from connecting that workspace.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

DOCKER = '''#!/usr/bin/env bash
echo "docker $*" >> "$CALLS"
case "$1 ${2:-}" in
  "service ps") [[ "${FAKE_CORE:-1}" == 1 ]] && echo task1 ;;
  "inspect --type")
      [[ "$*" == *NodeID* ]] && echo node1 || echo ctr1 ;;
  "node inspect") echo 10.0.0.7 ;;
  "service inspect") [[ "${FAKE_EDGE:-1}" == 1 ]] || exit 1 ;;
  "ps -q") [[ "${FAKE_ROUTE_DB:-1}" == 1 ]] && echo db1; true ;;
  "exec db1") echo T0ROUTE ;;
esac
'''
SSH = '''#!/usr/bin/env bash
echo "ssh $*" >> "$CALLS"
exit "${FAKE_SSH_RC:-0}"
'''


def _exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def run(tmp_path):
    repo = tmp_path / "hl-ops"
    (repo / "bin").mkdir(parents=True)
    shutil.copy(ROOT / "bin" / "slack-release.sh", repo / "bin")
    shutil.copy(ROOT / "base.toml", repo)
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    _exe(bindir / "docker", DOCKER)
    _exe(bindir / "ssh", SSH)
    key = tmp_path / "node_key"
    key.write_text("k", encoding="utf-8")
    calls = tmp_path / "calls.log"

    def go(org="probe", **env):
        calls.write_text("", encoding="utf-8")
        done = subprocess.run(
            ["bash", str(repo / "bin" / "slack-release.sh"), org], capture_output=True, text=True,
            env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "CALLS": str(calls),
                 "HL_NODE_SSH_KEY": str(key), "FLEETBOT_NODE_SSH_USER": "root", **env})
        return done, calls.read_text(encoding="utf-8")
    return go


def test_core_uninstalls_on_its_worker_then_the_route_db_releases_the_rest(run):
    done, calls = run()
    assert done.returncode == 0, done.stderr
    assert "root@10.0.0.7 docker exec 'ctr1' /usr/local/bin/hl-entry.sh hl slack-uninstall" in calls
    sql = next(line for line in calls.splitlines() if line.startswith("docker exec db1"))
    assert "instance_base_url = 'https://probe.stevin.app' AND status = 'active'" in sql
    assert "edge routes revoked: T0ROUTE" in done.stdout


@pytest.mark.parametrize("env", [{"FAKE_CORE": "0"}, {"FAKE_SSH_RC": "1"}])
def test_a_core_that_cannot_uninstall_still_gets_its_routes_released(run, env):
    done, calls = run(**env)
    assert done.returncode == 0, done.stderr
    assert "core did not release Slack" in done.stdout
    assert "docker exec db1" in calls


def test_refuses_when_hl_edge_is_deployed_but_its_route_db_is_down(run):
    done, _ = run(FAKE_ROUTE_DB="0")
    assert done.returncode == 1
    assert "refusing" in done.stderr


def test_a_fleet_without_hl_edge_has_nothing_to_release(run):
    done, calls = run(FAKE_EDGE="0")
    assert done.returncode == 0
    assert "docker exec db1" not in calls


def test_a_slug_that_could_break_the_sql_never_runs(run):
    done, calls = run(org="x'; drop")
    assert done.returncode == 2 and calls == ""
