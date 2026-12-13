"""Per-org Twilio secret delivery contracts."""

import importlib.util
import json
import os
import subprocess
import sys
import shutil
from pathlib import Path

from bot import orggen

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("hl_render_phone", ROOT / "bin" / "render.py")
render = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(render)


def _render(org: str, present: str, *, root: Path = ROOT) -> dict:
    result = subprocess.run(
        [sys.executable, "bin/render.py", org, "test:tag"],
        cwd=root,
        env={**os.environ, "HL_PRESENT_SECRETS": present},
        capture_output=True,
        check=True,
        text=True,
    )
    return json.loads(result.stdout)


def test_twilio_auth_token_is_a_per_org_core_secret():
    defs, mounts = render._secret_defs("larry1")
    assert defs["larry1_twilio_auth_token"] == {"external": True}
    assert {"source": "larry1_twilio_auth_token", "target": "twilio_auth_token"} in mounts
    assert "twilio_auth_token:HL_TWILIO_AUTH_TOKEN" in (ROOT / "bin" / "hl-entry.sh").read_text()


def test_maintenance_jobs_never_receive_the_twilio_token():
    defs, mounts = render._secret_defs("larry1", only_targets={"pg_password"})
    assert defs == {"larry1_pg_password": {"external": True}}
    assert mounts == [{"source": "larry1_pg_password", "target": "pg_password"}]


def test_configured_phone_org_renders_without_token_in_environment(tmp_path):
    # Live orgs can be offboarded; keep this delivery contract executable without
    # resurrecting their configuration. Run the real renderer against a fixture.
    (tmp_path / "bin").mkdir()
    for name in ("render.py", "hl-entry.sh"):
        shutil.copy2(ROOT / "bin" / name, tmp_path / "bin" / name)
    (tmp_path / "base.toml").write_text('[fleet]\ndomain = "example.test"\n')
    org = tmp_path / "orgs" / "phoneprobe"
    org.mkdir(parents=True)
    (org / "config.toml").write_text(
        '[env]\nHL_PHONE_VERIFICATION_ENABLED = "true"\n'
        'HL_PHONE_PUBLIC_ORIGIN = "https://phoneprobe.example.test"\n')
    stack = _render("phoneprobe", "phoneprobe_pg_password,phoneprobe_twilio_auth_token",
                    root=tmp_path)
    core = stack["services"]["core"]
    env = core["environment"]
    assert env["HL_PHONE_VERIFICATION_ENABLED"] == "true"
    assert env["HL_PHONE_PUBLIC_ORIGIN"] == "https://phoneprobe.example.test"
    assert env["HL_PUBLIC_URL"] == env["HL_PHONE_PUBLIC_ORIGIN"]
    assert env["HL_AUTH_ENABLED"] == "true"
    assert "HL_TWILIO_AUTH_TOKEN" not in env
    assert {"source": "phoneprobe_twilio_auth_token", "target": "twilio_auth_token"} in core["secrets"]


def test_existing_orgs_are_not_touched_by_the_phone_secret(bare_repo):
    for org in ("mark12", "mark13"):
        stack = _render(org, f"{org}_pg_password", root=bare_repo)
        assert f"{org}_twilio_auth_token" not in stack["secrets"]
        assert "HL_PHONE_VERIFICATION_ENABLED" not in stack["services"]["core"]["environment"]


def test_new_org_keeps_phone_disabled_until_an_operator_adds_a_token():
    plaintext = orggen.SECRETS_TEMPLATE.format(
        jwt_secret="jwt", resource_secret_key="key", pg_password="pg",
        admin_email="owner@example.com", admin_password="admin",
    )
    assert "twilio_auth_token=\n" in plaintext


def test_sip_signing_secret_is_per_org_and_excluded_from_maintenance():
    defs, mounts = render._secret_defs("larry2")
    assert defs["larry2_phone_sip_webhook_secret"] == {"external": True}
    assert {"source": "larry2_phone_sip_webhook_secret",
            "target": "phone_sip_webhook_secret"} in mounts
    assert "phone_sip_webhook_secret:HL_PHONE_SIP_WEBHOOK_SECRET" in (
        ROOT / "bin" / "hl-entry.sh").read_text()
    defs, mounts = render._secret_defs("larry2", only_targets={"pg_password"})
    assert defs == {"larry2_pg_password": {"external": True}}
    assert mounts == [{"source": "larry2_pg_password", "target": "pg_password"}]


def test_sip_secret_mount_never_exposes_the_value_in_stack_environment(bare_repo):
    stack = _render("larry2", "larry2_pg_password,larry2_phone_sip_webhook_secret",
                    root=bare_repo)
    core = stack["services"]["core"]
    assert "HL_PHONE_SIP_WEBHOOK_SECRET" not in core["environment"]
    assert {"source": "larry2_phone_sip_webhook_secret",
            "target": "phone_sip_webhook_secret"} in core["secrets"]
    # Adding the delivery slot does not enable SIP or redirect the shared number.
    assert core["environment"].get("HL_PHONE_SIP_ENABLED", "false") == "false"


def test_absent_sip_secret_never_mounts_another_orgs_key(bare_repo):
    stack = _render("larry2", "larry2_pg_password,larrybyyd_phone_sip_webhook_secret",
                    root=bare_repo)
    assert "larry2_phone_sip_webhook_secret" not in stack["secrets"]
    assert "larrybyyd_phone_sip_webhook_secret" not in stack["secrets"]
    assert all(m["target"] != "phone_sip_webhook_secret"
               for m in stack["services"]["core"]["secrets"])
