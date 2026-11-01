"""Shared SMTP sending account: rendered as fleet-wide secrets, off until base.toml opts in."""

import importlib.util
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("hl_render_mail", ROOT / "bin" / "render.py")
render = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(render)


ZOHO = {"acme_pg_password", "smtp_username", "smtp_password"}
GOOGLE = ZOHO | {"smtp_google_username", "smtp_google_password"}


def test_smtp_credentials_are_shared_core_secrets(monkeypatch):
    monkeypatch.setattr(render, "PRESENT", ZOHO)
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


def test_the_fleet_sends_through_one_zoho_account_over_ssl(monkeypatch):
    monkeypatch.setattr(render, "PRESENT", ZOHO)
    env = render._merge_env("acme", "example.test")
    assert env["HL_MAIL_BACKEND"] == "smtp"
    assert env["HL_SMTP_HOST"] == "smtp.zoho.com" and env["HL_SMTP_PORT"] == "465"
    # Zoho rejects a From that is not the authenticated account or one of its aliases.
    assert env["HL_MAIL_FROM"].endswith("<ola@olatech.ai>")
    base = tomllib.loads((ROOT / "base.toml").read_text())["env"]
    assert base["HL_MAIL_BACKEND"] == "smtp"           # the switch lives in base.toml, not an org


def test_an_org_can_override_the_from_header_only(monkeypatch):
    monkeypatch.setattr(render, "PRESENT", ZOHO)
    monkeypatch.setattr(render, "_load_toml", lambda p: (
        {"env": {"HL_MAIL_FROM": "Acme <acme@olatech.ai>"}} if "orgs" in str(p)
        else {"env": {"HL_MAIL_BACKEND": "smtp", "HL_MAIL_FROM": "Ola <ola@olatech.ai>",
                      "HL_SMTP_HOST": "smtp.zoho.com", "HL_SMTP_PORT": "465"}}))
    env = render._merge_env("acme", "example.test")
    assert env["HL_MAIL_FROM"] == "Acme <acme@olatech.ai>" and env["HL_SMTP_HOST"] == "smtp.zoho.com"


def test_the_shared_template_lists_the_smtp_slots_blank():
    text = (ROOT / "shared" / "secrets.example.env").read_text()
    assert "smtp_username=\n" in text and "smtp_password=\n" in text


def test_google_secrets_switch_account_host_and_from_together(monkeypatch):
    monkeypatch.setattr(render, "PRESENT", GOOGLE)
    defs, mounts = render._secret_defs("acme")
    smtp = sorted((m["source"], m["target"]) for m in mounts if m["target"].startswith("smtp_"))
    assert smtp == [("smtp_google_password", "smtp_password"),
                    ("smtp_google_username", "smtp_username")]   # the Zoho pair is not mounted
    assert "smtp_username" not in defs and "smtp_password" not in defs
    env = render._merge_env("acme", "example.test")
    assert env["HL_SMTP_HOST"] == "smtp.gmail.com" and env["HL_SMTP_PORT"] == "465"
    assert env["HL_MAIL_FROM"] == "Stevin <noreply@stevinhq.com>"


def test_half_a_google_pair_keeps_zoho(monkeypatch):
    monkeypatch.setattr(render, "PRESENT", ZOHO | {"smtp_google_username"})
    _, mounts = render._secret_defs("acme")
    assert {m["source"] for m in mounts if m["target"].startswith("smtp_")} == {
        "smtp_username", "smtp_password"}
    assert render._merge_env("acme", "example.test")["HL_SMTP_HOST"] == "smtp.zoho.com"
