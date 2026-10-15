"""Shared Realtime secret delivery and least-privilege rendering contracts."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "hl_render_realtime", ROOT / "bin" / "render.py"
)
render = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(render)


def test_realtime_key_is_a_shared_core_secret():
    defs, mounts = render._secret_defs("mark12")
    assert defs["realtime_api_key"] == {"external": True}
    assert {
        "source": "realtime_api_key",
        "target": "realtime_api_key",
    } in mounts
    assert (
        "realtime_api_key:HL_REALTIME_API_KEY"
        in (ROOT / "bin" / "hl-entry.sh").read_text()
    )


def test_secret_target_filter_keeps_maintenance_jobs_least_privileged():
    defs, mounts = render._secret_defs("mark12", only_targets={"pg_password"})
    assert defs == {"mark12_pg_password": {"external": True}}
    assert mounts == [{"source": "mark12_pg_password", "target": "pg_password"}]


def test_absent_realtime_secret_leaves_existing_org_unmounted():
    result = subprocess.run(
        [sys.executable, "bin/render.py", "iris", "test:tag"],
        cwd=ROOT,
        env={**os.environ, "HL_PRESENT_SECRETS": "iris_pg_password"},
        capture_output=True,
        check=True,
        text=True,
    )
    stack = json.loads(result.stdout)

    assert "iris_realtime_api_key" not in stack["secrets"]
    assert not any(
        mount["target"] == "realtime_api_key"
        for mount in stack["services"]["core"]["secrets"]
    )


def test_present_realtime_secret_is_mounted_without_entering_stack_environment():
    result = subprocess.run(
        [sys.executable, "bin/render.py", "iris", "test:tag"],
        cwd=ROOT,
        env={
            **os.environ,
            "HL_PRESENT_SECRETS": "iris_pg_password,realtime_api_key",
        },
        capture_output=True,
        check=True,
        text=True,
    )
    stack = json.loads(result.stdout)
    core = stack["services"]["core"]

    assert {
        "source": "realtime_api_key",
        "target": "realtime_api_key",
    } in core["secrets"]
    assert "HL_REALTIME_API_KEY" not in core["environment"]


@pytest.mark.parametrize("present,expected", [
    ("realtime_api_key", [{"source": "realtime_api_key", "target": "realtime_api_key"}]),
    ("probe_realtime_api_key", []),
    ("realtime_api_key,probe_realtime_api_key", [
        {"source": "realtime_api_key", "target": "realtime_api_key"}]),
    ("", []),
])
def test_shared_only_selection_in_a_clean_renderer_process(present, expected):
    result = subprocess.run(
        [sys.executable, "bin/render.py", "probe", "test:tag"], cwd=ROOT,
        env={**os.environ, "HL_PRESENT_SECRETS": present},
        capture_output=True, text=True, check=True,
    )
    stack = json.loads(result.stdout)
    mounts = stack["services"]["core"].get("secrets", [])
    assert [m for m in mounts if m["target"] == "realtime_api_key"] == expected
    assert "probe_realtime_api_key" not in stack.get("secrets", {})
    assert "HL_REALTIME_API_KEY" not in stack["services"]["core"]["environment"]
