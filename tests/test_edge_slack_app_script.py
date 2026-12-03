"""bin/edge-slack-app.sh — a new Slack app joins hl-edge without losing the apps already there.

The app list lives in an immutable docker secret, so the script swaps the edge onto a copy and
back. The fake docker keeps secrets as files, which lets the tests read the final state.
"""
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SECRET = "hl-edge_slack_extra_apps"
BETA = "A0CN312V9QE:" + "b" * 32
NEW = "A0LIVEPROD1"
SIGNING = "a" * 32

DOCKER = r'''#!/usr/bin/env bash
echo "docker $*" >> "$CALLS"
case "$1 ${2:-}" in
  "service inspect")
      [[ "${FAKE_EDGE:-1}" == 1 ]] || exit 1
      if [[ "$*" == *Secrets* ]]; then cat "$STATE/mounted"
      elif [[ "$*" == *Env* ]]; then echo "HLEDGE_SLACK_APP_ID=A0CJJ5NE8NP"; fi ;;
  "ps -q") [[ "${FAKE_CTR:-1}" == 1 ]] && echo ctr1; true ;;
  "exec ctr1") cat "$STATE/secrets/$(cat "$STATE/mounted")" ;;
  "secret ls") ls "$STATE/secrets" ;;
  "secret rm")
      shift 2
      for name in "$@"; do
        grep -qx "$name" "$STATE/mounted" && { echo "secret in use" >&2; exit 1; }
        [[ -f "$STATE/secrets/$name" ]] || exit 1
        rm "$STATE/secrets/$name"
      done ;;
  "secret create")
      [[ -f "$STATE/secrets/$3" ]] && exit 1
      cat > "$STATE/secrets/$3" ;;
  "service update")
      [[ "${FAKE_FAIL_UPDATE:-0}" == "$(grep -c 'service update' "$CALLS")" ]] && exit 1
      src="$(sed -n 's/.*source=\([^,]*\),.*/\1/p' <<< "$*")"
      [[ -f "$STATE/secrets/$src" ]] || exit 1
      cat "$STATE/mounted" > "$STATE/previous"
      echo "$src" > "$STATE/mounted" ;;
esac
'''


@pytest.fixture
def edge(tmp_path):
    state = tmp_path / "state"
    (state / "secrets").mkdir(parents=True)
    (state / "secrets" / SECRET).write_text(BETA, encoding="utf-8")
    (state / "mounted").write_text(SECRET + "\n", encoding="utf-8")
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    docker = bindir / "docker"
    docker.write_text(DOCKER, encoding="utf-8")
    docker.chmod(0o755)
    calls = tmp_path / "calls.log"

    def go(app=NEW, signing=SIGNING, **env):
        calls.write_text("", encoding="utf-8")
        done = subprocess.run(
            ["bash", str(ROOT / "bin" / "edge-slack-app.sh"), app], input=signing,
            capture_output=True, text=True,
            env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "CALLS": str(calls),
                 "STATE": str(state), **env})
        return done, calls.read_text(encoding="utf-8")

    go.value = lambda: (state / "secrets" / SECRET).read_text(encoding="utf-8")
    go.secrets = lambda: sorted(p.name for p in (state / "secrets").iterdir())
    go.mounted = lambda: (state / "mounted").read_text(encoding="utf-8").strip()
    go.secret = lambda name: (state / "secrets" / name).read_text(encoding="utf-8")
    go.previous = lambda: (state / "previous").read_text(encoding="utf-8").strip()
    return go


def test_a_new_app_is_appended_and_the_edge_ends_on_the_declared_secret(edge):
    done, calls = edge()
    assert done.returncode == 0, done.stderr
    assert edge.value() == f"{BETA},{NEW}:{SIGNING}"
    assert edge.mounted() == SECRET
    assert calls.count("service update") == 2
    assert SIGNING not in done.stdout + done.stderr + calls


def test_an_app_already_configured_does_not_restart_the_edge(edge):
    edge()
    done, calls = edge()
    assert done.returncode == 0 and "already configured" in done.stdout
    assert "service update" not in calls and "secret" not in calls.replace("/run/secrets", "")


def test_a_different_signing_secret_needs_overwrite(edge):
    edge()
    done, calls = edge(signing="c" * 32)
    assert done.returncode != 0 and "different signing secret" in done.stderr
    assert "service update" not in calls
    done, _ = edge(signing="c" * 32, OVERWRITE="true")
    assert done.returncode == 0, done.stderr
    assert edge.value() == f"{BETA},{NEW}:{'c' * 32}"


def test_a_run_that_died_on_the_way_back_is_finished_by_the_next_run(edge):
    done, _ = edge(FAKE_FAIL_UPDATE="2")
    assert done.returncode != 0 and edge.mounted().startswith(SECRET + "_")
    done, calls = edge()
    assert done.returncode == 0, done.stderr
    assert edge.value() == f"{BETA},{NEW}:{SIGNING}"
    assert edge.mounted() == SECRET and calls.count("service update") == 1


def test_a_rollback_of_the_service_still_finds_its_secret(edge):
    """Swarm keeps the previous spec; the copy it mounts must outlive the run, same list."""
    edge()
    assert edge.previous() in edge.secrets()
    assert edge.secret(edge.previous()) == edge.value()
    first = edge.previous()
    done, _ = edge(signing="c" * 32, OVERWRITE="true")
    assert done.returncode == 0, done.stderr
    assert edge.secrets() == sorted([SECRET, edge.previous()]) and edge.previous() != first
    assert edge.secret(edge.previous()) == edge.value()


@pytest.mark.parametrize("app, signing, env, said", [
    ("liveprod", SIGNING, {}, "not a Slack app id"),
    (NEW, "short", {}, "32 hex"),
    ("A0CJJ5NE8NP", SIGNING, {}, "official app"),
    (NEW, SIGNING, {"FAKE_EDGE": "0"}, "not deployed"),
    (NEW, SIGNING, {"FAKE_CTR": "0"}, "no running container"),
])
def test_a_bad_request_changes_nothing(edge, app, signing, env, said):
    done, calls = edge(app, signing, **env)
    assert done.returncode != 0 and said in done.stderr
    assert "secret create" not in calls and "service update" not in calls
    assert edge.value() == BETA
