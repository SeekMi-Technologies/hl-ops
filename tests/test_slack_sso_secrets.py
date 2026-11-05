"""Slack login and bot credentials stay in one org's secret boundary."""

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
SLACK_KEYS = ("slack_client_id", "slack_client_secret", "slack_bot_token", "slack_edge_key")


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


def test_only_the_target_org_receives_its_slack_credentials(isolated_render_repo):
    present = [f"ssofixture_{key}" for key in SLACK_KEYS]
    stack = _render(isolated_render_repo, "ssofixture", present)
    mounts = stack["services"]["core"]["secrets"]
    for key in SLACK_KEYS:
        assert {"source": f"ssofixture_{key}", "target": key} in mounts
        assert "HL_" + key.upper() not in stack["services"]["core"]["environment"]
    other = _render(isolated_render_repo, "unrelated", present)
    assert not any(m["target"].startswith("slack_")
                   for m in other["services"]["core"]["secrets"])
    assert not any(k.startswith("ssofixture_slack_") for k in other["secrets"])


def test_absent_or_bare_fleet_slack_secrets_do_not_enable_an_org(isolated_render_repo):
    stack = _render(isolated_render_repo, "ssofixture", list(SLACK_KEYS))
    assert not any(m["target"].startswith("slack_")
                   for m in stack["services"]["core"]["secrets"])


def test_database_maintenance_never_receives_slack_credentials(monkeypatch):
    monkeypatch.setattr(render, "PRESENT", {
        "ssofixture_pg_password", *(f"ssofixture_{key}" for key in SLACK_KEYS),
    })
    definitions, mounts = render._secret_defs("ssofixture", only_targets={"pg_password"})
    assert definitions == {"ssofixture_pg_password": {"external": True}}
    assert mounts == [{"source": "ssofixture_pg_password", "target": "pg_password"}]


@pytest.mark.parametrize("key", SLACK_KEYS)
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


def test_real_entrypoint_exports_login_and_bot_files(tmp_path):
    # Substitute only the physical mount root; execute the real shim and mapping.
    expected = {"HL_" + key.upper(): f"test-{key}" for key in SLACK_KEYS}
    for key in SLACK_KEYS:
        (tmp_path / key).write_text(expected["HL_" + key.upper()])
    shim = tmp_path / "entry.sh"
    shim.write_text((ROOT / "bin/hl-entry.sh").read_text().replace(
        "/run/secrets/", str(tmp_path) + "/"))
    env = {k: v for k, v in os.environ.items() if not k.startswith("HL_SLACK_")}
    result = subprocess.run([
        "sh", str(shim), sys.executable, "-c",
        ("import json, os, sys; expected=json.loads(sys.argv[1]); "
         "assert all(os.environ[k]==v for k,v in expected.items())"), json.dumps(expected),
    ], env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert not any(value in result.stdout + result.stderr for value in expected.values())


def test_only_oidc_credentials_do_not_mount_bot_keys(isolated_render_repo):
    stack = _render(isolated_render_repo, "ssofixture", [
        "ssofixture_slack_client_id", "ssofixture_slack_client_secret",
    ])
    targets = {m["target"] for m in stack["services"]["core"]["secrets"]}
    assert {"slack_client_id", "slack_client_secret"} <= targets
    assert not {"slack_bot_token", "slack_edge_key"} & targets


def test_org_secret_workflow_offers_the_same_slack_slots():
    import yaml

    workflow = yaml.safe_load((ROOT / ".github/workflows/org-secret.yml").read_text())
    # PyYAML's YAML 1.1 parser treats GitHub Actions' `on` key as True.
    trigger = workflow.get("on", workflow.get(True))
    options = trigger["workflow_dispatch"]["inputs"]["key"]["options"]
    assert set(SLACK_KEYS) <= set(options)
    assert set(options) == set(setter.SETTABLE)
