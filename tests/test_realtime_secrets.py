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


def test_absent_realtime_secret_leaves_existing_org_unmounted(bare_repo):
    result = subprocess.run(
        [sys.executable, "bin/render.py", "iris", "test:tag"],
        cwd=bare_repo,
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


def test_present_realtime_secret_is_mounted_without_entering_stack_environment(bare_repo):
    result = subprocess.run(
        [sys.executable, "bin/render.py", "iris", "test:tag"],
        cwd=bare_repo,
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
def test_shared_only_selection_in_a_clean_renderer_process(present, expected, bare_repo):
    result = subprocess.run(
        [sys.executable, "bin/render.py", "probe", "test:tag"], cwd=bare_repo,
        env={**os.environ, "HL_PRESENT_SECRETS": present},
        capture_output=True, text=True, check=True,
    )
    stack = json.loads(result.stdout)
    mounts = stack["services"]["core"].get("secrets", [])
    assert [m for m in mounts if m["target"] == "realtime_api_key"] == expected
    assert "probe_realtime_api_key" not in stack.get("secrets", {})
    assert "HL_REALTIME_API_KEY" not in stack["services"]["core"]["environment"]


def _org(tmp_path, monkeypatch, org_deploy="", fleet=""):
    (tmp_path / "orgs" / "probe").mkdir(parents=True)
    (tmp_path / "orgs" / "probe" / "config.toml").write_text(
        '[env]\nHL_LIVE_MODEL = "x"\n\n[deploy]\n' + org_deploy)
    (tmp_path / "base.toml").write_text("[fleet]\n" + fleet)
    monkeypatch.setattr(render, "ROOT", tmp_path)


def _live_mounts(present):
    render.PRESENT = present
    defs, mounts = render._secret_defs("probe")
    live = [m for m in mounts if m["target"] == "realtime_api_key"]
    assert all(m["source"] in defs for m in live)
    return live


def test_an_org_moves_to_a_versioned_live_secret_on_the_same_target(tmp_path, monkeypatch):
    monkeypatch.setattr(render, "PRESENT", None)
    both = {"realtime_api_key", "realtime_api_key_20261212"}
    _org(tmp_path, monkeypatch)
    assert _live_mounts(both) == [
        {"source": "realtime_api_key", "target": "realtime_api_key"}]
    _org(tmp_path / "a", monkeypatch, 'live_secret = "realtime_api_key_20261212"\n')
    assert _live_mounts(both) == [
        {"source": "realtime_api_key_20261212", "target": "realtime_api_key"}]
    _org(tmp_path / "b", monkeypatch, fleet='live_secret = "realtime_api_key_20261212"\n')
    assert _live_mounts(both) == [
        {"source": "realtime_api_key_20261212", "target": "realtime_api_key"}]
    _org(tmp_path / "c", monkeypatch, 'live_secret = "realtime_api_key"\n',
         fleet='live_secret = "realtime_api_key_20261212"\n')
    assert _live_mounts(both) == [
        {"source": "realtime_api_key", "target": "realtime_api_key"}]


def test_a_missing_or_malformed_versioned_live_secret_refuses_to_render(tmp_path, monkeypatch):
    monkeypatch.setattr(render, "PRESENT", None)
    _org(tmp_path, monkeypatch, 'live_secret = "realtime_api_key_20261212"\n')
    with pytest.raises(SystemExit, match="does not exist"):
        _live_mounts({"realtime_api_key"})
    for i, bad in enumerate(('"deepseek_api_key"', '"probe_realtime_api_key"',
                             '"realtime_api_key_"', '"realtime_api_key_A"', "7")):
        _org(tmp_path / str(i), monkeypatch, "live_secret = " + bad + "\n")
        with pytest.raises(SystemExit, match="live_secret must be"):
            _live_mounts({"realtime_api_key", "deepseek_api_key"})


def test_the_live_secret_name_is_read_with_a_real_toml_parser(tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "orgs/probe").mkdir(parents=True)
    for name in ("live_secret.py", "render.py", "hl-entry.sh"):
        (tmp_path / "bin" / name).write_text((ROOT / "bin" / name).read_text())
    (tmp_path / "base.toml").write_text('[ fleet ]\nlive_secret = "realtime_api_key_old"\n')
    (tmp_path / "orgs/probe/config.toml").write_text(
        "[ deploy ]\n\"live_secret\" = 'realtime_api_key_20261212'\n")

    def name(org):
        return subprocess.run(
            [sys.executable, "bin/live_secret.py", org],
            cwd=tmp_path, capture_output=True, text=True, check=False)

    done = name("probe")
    assert (done.returncode, done.stdout) == (0, "realtime_api_key_20261212\n"), done.stderr
    done = name("other")
    assert (done.returncode, done.stdout) == (0, "realtime_api_key_old\n"), done.stderr
    (tmp_path / "orgs/probe/config.toml").write_text('[deploy]\nlive_secret = "nope"\n')
    done = name("probe")
    assert done.returncode != 0 and done.stdout == ""
    assert name("../probe").returncode != 0


def test_the_fleet_default_is_a_name_every_org_can_resolve():
    name = render.tomllib.loads((ROOT / "base.toml").read_text())["fleet"]["live_secret"]
    assert render._LIVE_SECRET_NAME.fullmatch(name)
    for org in sorted(p.name for p in (ROOT / "orgs").iterdir() if (p / "config.toml").exists()):
        result = subprocess.run([sys.executable, "bin/live_secret.py", org], cwd=ROOT,
                                capture_output=True, text=True, check=True)
        assert render._LIVE_SECRET_NAME.fullmatch(result.stdout.strip())
