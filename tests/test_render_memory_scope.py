"""One-shot USER-memory migration stack rendering, without Docker or network."""

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _render(mode: str) -> dict:
    env = {
        **os.environ,
        "HL_PRESENT_SECRETS": ",".join(
            [
                "acme_pg_password",
                "acme_realtime_api_key",
                "realtime_api_key",
                "deepseek_api_key",
            ]
        ),
    }
    output = subprocess.run(
        [
            sys.executable,
            "bin/render_memory_scope.py",
            "acme",
            "test:sha",
            mode,
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        check=True,
        text=True,
    ).stdout
    return json.loads(output)


def test_dry_run_is_private_single_shot_and_reuses_core_identity_wiring():
    stack = _render("dry-run")
    service = stack["services"]["memory_scope"]

    assert service["image"] == "test:sha"
    assert service["command"] == [
        "python",
        "-m",
        "hidden_layer.memory.scope_migration",
        "--tenant",
        "acme",
    ]
    assert service["deploy"]["restart_policy"] == {"condition": "none"}
    # The module global render.PLACEMENT_LABELS is not reset between calls, so this job used
    # to render with no label constraint at all while claiming the core's placement policy.
    # acme carries no hostname pin any more (reservations + the landlock policy place it), so
    # the job's constraints are exactly the fleet's: worker role AND the landlock label.
    assert service["deploy"]["placement"]["constraints"] == [
        "node.role==worker",
        "node.labels.landlock==true",
    ]
    assert "labels" not in service["deploy"]
    assert service["networks"] == ["data"]
    assert stack["networks"] == {"data": {"external": True, "name": "hl-data"}}
    assert service["secrets"] == [{"source": "acme_pg_password", "target": "pg_password"}]
    assert service["environment"]["HL_PG_DBNAME"] == "hl_acme"
    assert service["environment"]["HL_PG_USER"] == "acme"
    assert service["deploy"]["resources"]["limits"] == {"memory": "256M"}


def test_mutating_modes_select_only_the_packaged_explicit_flag():
    assert _render("apply")["services"]["memory_scope"]["command"][-1] == "--apply"
    assert _render("rollback")["services"]["memory_scope"]["command"][-1] == "--rollback"


def test_audit_selects_the_packaged_read_only_module():
    assert _render("audit")["services"]["memory_scope"]["command"] == [
        "python",
        "-m",
        "hidden_layer.memory.history_audit",
        "--tenant",
        "acme",
    ]


def test_renderer_rejects_untrusted_org_and_unknown_mode():
    for org, mode, message in (
        ("ACME;bad", "dry-run", "org must contain only lowercase"),
        ("acme", "delete", "mode must be audit, dry-run, apply, or rollback"),
    ):
        result = subprocess.run(
            [sys.executable, "bin/render_memory_scope.py", org, "test:sha", mode],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0
        assert message in result.stderr
