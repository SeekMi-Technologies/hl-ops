"""Slack OIDC client delivery stays in one org's secret boundary."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


render = _module("hl_render_slack", "bin/render.py")
setter = _module("hl_set_org_slack", ".github/scripts/set-org-secret.py")


@pytest.fixture
def isolated_render_repo(tmp_path):
    (tmp_path / "bin").mkdir()
    for name in ("render.py", "hl-entry.sh"):
        shutil.copyfile(ROOT / "bin" / name, tmp_path / "bin" / name)
    shutil.copyfile(ROOT / "base.toml", tmp_path / "base.toml")
    for org in ("ssofixture", "unrelated"):
        directory = tmp_path / "orgs" / org
        directory.mkdir(parents=True)
        (directory / "config.toml").write_text("[env]\n")
    return tmp_path


def _render(repo, org, present):
    result = subprocess.run(
        [sys.executable, "bin/render.py", org, "test:tag"],
        cwd=repo,
        env={**os.environ, "HL_PRESENT_SECRETS": ",".join(present)},
        capture_output=True, text=True, check=True,
    )
    return json.loads(result.stdout)


def test_only_the_target_org_receives_its_slack_client(isolated_render_repo):
    present = ["ssofixture_slack_client_id", "ssofixture_slack_client_secret"]
    stack = _render(isolated_render_repo, "ssofixture", present)
    mounts = stack["services"]["core"]["secrets"]
    for key in ("slack_client_id", "slack_client_secret"):
        assert {"source": f"ssofixture_{key}", "target": key} in mounts
        assert "HL_" + key.upper() not in stack["services"]["core"]["environment"]
    other = _render(isolated_render_repo, "unrelated", present)
    assert not any(m["target"].startswith("slack_")
                   for m in other["services"]["core"]["secrets"])
    assert not any(k.startswith("ssofixture_slack_") for k in other["secrets"])


def test_absent_or_bare_fleet_slack_secrets_do_not_enable_an_org(isolated_render_repo):
    stack = _render(isolated_render_repo, "ssofixture", ["slack_client_id", "slack_client_secret"])
    assert not any(m["target"].startswith("slack_")
                   for m in stack["services"]["core"]["secrets"])


def test_database_maintenance_never_receives_slack_credentials(monkeypatch):
    monkeypatch.setattr(render, "PRESENT", {
        "ssofixture_pg_password", "ssofixture_slack_client_id", "ssofixture_slack_client_secret",
    })
    definitions, mounts = render._secret_defs("ssofixture", only_targets={"pg_password"})
    assert definitions == {"ssofixture_pg_password": {"external": True}}
    assert mounts == [{"source": "ssofixture_pg_password", "target": "pg_password"}]


@pytest.mark.parametrize("key", ["slack_client_id", "slack_client_secret"])
def test_org_secret_setter_accepts_slack_slots_without_allowing_bootstrap_keys(key):
    assert setter.validate({
        "org": "ssofixture", "key": key, "value": "test-oidc-value",
        "sops_age_key": "AGE-SECRET-KEY-test",
    }) == ("ssofixture", key, "test-oidc-value", False)
    with pytest.raises(setter.SetError):
        setter.validate({
            "org": "ssofixture", "key": "jwt_secret", "value": "test-value",
            "sops_age_key": "AGE-SECRET-KEY-test",
        })


def test_real_entrypoint_exports_both_slack_files(tmp_path):
    # Substitute only the physical mount root; execute the real shim and mapping.
    (tmp_path / "slack_client_id").write_text("test-client-id")
    (tmp_path / "slack_client_secret").write_text("test-client-secret")
    shim = tmp_path / "entry.sh"
    shim.write_text((ROOT / "bin/hl-entry.sh").read_text().replace(
        "/run/secrets/", str(tmp_path) + "/"))
    env = {k: v for k, v in os.environ.items() if not k.startswith("HL_SLACK_")}
    result = subprocess.run([
        "sh", str(shim), sys.executable, "-c",
        "import os; assert os.environ['HL_SLACK_CLIENT_ID']=='test-client-id'; "
        "assert os.environ['HL_SLACK_CLIENT_SECRET']=='test-client-secret'",
    ], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "test-client-secret" not in result.stdout + result.stderr


def test_managed_slack_pilot_mounts_only_its_own_installation_keys(isolated_render_repo):
    pilot = _module("slack_pilot_config", "services/slack-onboarding/core-config.py")
    orgs = isolated_render_repo / "orgs"
    org = orgs / pilot.ORG
    org.mkdir()
    image = "ghcr.io/seekmi-technologies/stevin-webui@sha256:" + "a" * 64
    source = '[env]\n\n[deploy]\nimage_channel = "org"\nartifact_store = "disabled"\n'
    (org / "config.toml").write_text(pilot.render(source, "ATEST", image))
    slots = ("slack_client_id", "slack_client_secret", "slack_edge_key", "resource_secret_key")
    offered = [f"{pilot.ORG}_{slot}" for slot in slots]
    stack = _render(isolated_render_repo, pilot.ORG, offered)
    core = stack["services"]["core"]
    assert stack["services"]["webui"]["image"] == image
    assert core["environment"]["HL_SLACK_TEAM_ID"] == pilot.TEAM
    assert core["environment"]["HL_SLACK_MANAGED_INSTALL_ENABLED"] == "true"
    for slot in slots:
        assert {"source": f"{pilot.ORG}_{slot}", "target": slot} in core["secrets"]
        assert f"HL_{slot.upper()}" not in core["environment"]
    other = _render(isolated_render_repo, "unrelated", offered)
    assert "webui" not in other["services"]
    assert not (set(offered) & set(other["secrets"]))
