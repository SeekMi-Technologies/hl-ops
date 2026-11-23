"""webui-release: only the newest dispatch may pin and roll.

2026-11-21: runs #10-#13, cancelled in a burst the day before, were re-run after #15 had
rolled, and each put the 13-org fleet back on its older image (~14 min a run).

Fake `gh` on PATH answers the "newest dispatched run" query.
"""
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".github" / "scripts" / "webui-release-superseded.sh"


@pytest.fixture
def check(tmp_path):
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text('#!/usr/bin/env bash\necho "gh $*" >> "$CALLS"\n'
                  '[[ -n "${FAKE_NEWEST:-}" ]] || exit 1\n'
                  'echo "$FAKE_NEWEST https://github.test/runs/$FAKE_NEWEST"\n', encoding="utf-8")
    gh.chmod(0o755)
    calls = tmp_path / "calls.log"
    calls.write_text("", encoding="utf-8")

    def run(run_number, newest="", event="repository_dispatch"):
        done = subprocess.run(
            ["bash", str(SCRIPT)], capture_output=True, text=True,
            env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "CALLS": str(calls),
                 "GITHUB_REPOSITORY": "o/r", "EVENT_NAME": event,
                 "RUN_NUMBER": str(run_number), "FAKE_NEWEST": str(newest)},
        )
        return done, calls.read_text(encoding="utf-8")

    return run


def test_a_dispatch_with_a_later_dispatch_is_superseded(check):
    done, log = check(13, newest=15)
    assert done.returncode == 0, done.stderr
    assert done.stdout == "superseded=true\n"
    assert "superseded by run #15 (https://github.test/runs/15)" in done.stderr
    assert "actions/workflows/webui-release.yml/runs?event=repository_dispatch&per_page=1" in log


def test_the_newest_dispatch_rolls_also_when_re_run(check):
    done, _ = check(15, newest=15)
    assert done.returncode == 0, done.stderr
    assert done.stdout == "superseded=false\n"


def test_a_hand_started_rollback_is_never_superseded(check):
    done, log = check(13, newest=15, event="workflow_dispatch")
    assert done.returncode == 0, done.stderr
    assert done.stdout == "superseded=false\n"
    assert log == ""


def test_an_unreadable_run_list_fails_the_run_instead_of_rolling(check):
    done, _ = check(13)
    assert done.returncode != 0
    assert "superseded=" not in done.stdout
