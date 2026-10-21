"""Shared SMTP sending account: rendered as fleet-wide secrets, off until base.toml opts in."""

import importlib.util
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("hl_render_mail", ROOT / "bin" / "render.py")
render = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(render)


def test_smtp_credentials_are_shared_core_secrets():
    defs, mounts = render._secret_defs("acme")
    entry = (ROOT / "bin" / "hl-entry.sh").read_text()
    for key, var in (("smtp_username", "HL_SMTP_USERNAME"), ("smtp_password", "HL_SMTP_PASSWORD")):
        assert defs[key] == {"external": True}          # bare name: one value fleet-wide
        assert {"source": key, "target": key} in mounts
        assert f"{key}:{var}" in entry
        assert key not in render.ORG_SECRETS           # never a per-org slot


def test_absent_smtp_secrets_are_not_referenced(monkeypatch):
    # A fleet that has not materialised the sending account must still deploy: render only
    # wires the secrets that exist (same contract as langfuse/composio_webhook).
    monkeypatch.setattr(render, "PRESENT", {"acme_pg_password", "acme_jwt_secret"})
    defs, mounts = render._secret_defs("acme")
    assert "smtp_username" not in defs and "smtp_password" not in defs
    assert not [m for m in mounts if m["target"].startswith("smtp_")]


def test_mail_stays_on_the_log_backend_until_the_fleet_opts_in():
    env = render._merge_env("acme", "example.test")
    assert "HL_MAIL_BACKEND" not in env                 # app default "log": no SMTP at boot
    assert env["HL_SMTP_PORT"] == "465" and "HL_MAIL_FROM" in env
    base = tomllib.loads((ROOT / "base.toml").read_text())["env"]
    assert base.get("HL_MAIL_BACKEND") != "smtp"


def test_the_shared_template_lists_the_smtp_slots_blank():
    text = (ROOT / "shared" / "secrets.example.env").read_text()
    assert "smtp_username=\n" in text and "smtp_password=\n" in text
