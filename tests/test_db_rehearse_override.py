"""The copy-only baseline escape hatch must be bound before any external command runs."""

import os
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "bin" / "db-rehearse.sh"


def _run(**env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), "mark12", "ghcr.io/example/hidden-layer:probe"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PG_ADMIN_URL": "postgresql://unused/unused",
            "HL_BASELINE_ALLOW_AHEAD": "1",
            **env,
        },
    )


def test_copy_override_refuses_a_different_org_binding() -> None:
    done = _run(
        HL_BASELINE_ALLOW_AHEAD_ORG="sandbox",
        HL_EXPECTED_AHEAD_TABLES="realtime_voice_sessions",
    )
    assert done.returncode == 2
    assert "must equal 'mark12'" in done.stderr


def test_copy_override_requires_an_exact_table_catalog() -> None:
    done = _run(
        HL_BASELINE_ALLOW_AHEAD_ORG="mark12",
        HL_EXPECTED_AHEAD_TABLES="realtime_voice_sessions, bad-table",
    )
    assert done.returncode == 2
    assert "exact comma-separated" in done.stderr


def test_copy_override_accepts_the_workflow_boolean_spelling() -> None:
    done = _run(
        HL_BASELINE_ALLOW_AHEAD="true",
        HL_BASELINE_ALLOW_AHEAD_ORG="sandbox",
        HL_EXPECTED_AHEAD_TABLES="realtime_voice_sessions",
    )
    assert done.returncode == 2
    assert "must equal 'mark12'" in done.stderr


def test_copy_override_rejects_an_ambiguous_boolean_value() -> None:
    done = _run(HL_BASELINE_ALLOW_AHEAD="yes")
    assert done.returncode == 2
    assert "must be 0/1 or false/true" in done.stderr


def test_shape_diff_excludes_only_dynamic_tenant_memory_tables() -> None:
    script = SCRIPT.read_text(encoding="utf-8")
    assert script.count("!~ '^agent_memory_.+'")==3
    assert script.count("= 'agent_memory_default'")==3
    assert "before_dynamic_memory" in script
    assert '"$before_dynamic_memory" == "$after_dynamic_memory"' in script


def test_failed_copy_preflight_exits_before_normal_upgrade() -> None:
    script = SCRIPT.read_text(encoding="utf-8")
    stop = script.index("rehearsal stopped: the copy is ahead of baseline")
    exit_after_stop = script.index("exit 1", stop)
    normal_upgrade = script.index('hl "$COPY_DB" db-upgrade', exit_after_stop)
    assert stop < exit_after_stop < normal_upgrade


def test_copy_and_deploy_parsers_accept_catalogs_without_terminal_punctuation() -> None:
    parser = "sed -n 's/.*account for: \\(.*\\)$/\\1/p'"
    assert parser in SCRIPT.read_text(encoding="utf-8")
    assert parser in (ROOT / "bin" / "deploy.sh").read_text(encoding="utf-8")
