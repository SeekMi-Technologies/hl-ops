"""Fail-closed contract for the reusable per-org secret setter (org-secret workflow)."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".github/scripts/set-org-secret.py"
WORKFLOW = ROOT / ".github/workflows/org-secret.yml"

_spec = importlib.util.spec_from_file_location("hl_render_orgsecret", ROOT / "bin" / "render.py")
render = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(render)


def _script_constants() -> dict:
    ns: dict = {}
    tree = ast.parse(SCRIPT.read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and node.targets[0].id in {"SETTABLE", "REQUIRED"}:
            ns[node.targets[0].id] = ast.literal_eval(node.value)
    return ns


def test_script_parses_as_manager_python_36():
    ast.parse(SCRIPT.read_text(), filename=str(SCRIPT), feature_version=(3, 6))


def test_settable_slots_are_mounted_org_secrets_and_never_the_provisioning_quartet():
    consts = _script_constants()
    assert set(consts["SETTABLE"]) <= set(render.ORG_SECRETS)
    assert not set(consts["SETTABLE"]) & {"jwt_secret", "pg_password", "admin_password"}
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    options = workflow["on"]["workflow_dispatch"]["inputs"]["key"]["options"]
    assert set(options) == set(consts["SETTABLE"])


def _write_fake_sops(path: Path) -> None:
    path.write_text(
        textwrap.dedent(
            r"""
            #!/usr/bin/env python3
            import pathlib, sys
            args = sys.argv[1:]
            if "--decrypt" in args:
                sys.stdout.buffer.write(pathlib.Path(args[-1]).read_bytes())
            elif "--encrypt" in args:
                raw = sys.stdin.buffer.read()
                out = raw
                for secret in (b"sk-test-provider-123456789", b"target-jwt", b"target-pg", b"target-admin"):
                    out = out.replace(secret, b"[encrypted]")
                sys.stdout.buffer.write(b"ENC\n" + out)
            else:
                raise SystemExit(3)
            """
        ).lstrip()
    )
    path.chmod(0o700)


def _run(tmp_path: Path, *, existing: str = "", overwrite: bool = False, **payload_over):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(parents=True)
    _write_fake_sops(fake_bin / "sops")
    target = tmp_path / "in.enc"
    output = tmp_path / "out.enc"
    payload = tmp_path / "payload.json"
    target.write_text(
        "jwt_secret=target-jwt\npg_password=target-pg\nadmin_email=a@example.com\n"
        "admin_password=target-admin\n" + (f"realtime_api_key={existing}\n" if existing else "")
    )
    body = {
        "org": "larry1",
        "key": "realtime_api_key",
        "value": "sk-test-provider-123456789",
        "overwrite": overwrite,
        "sops_age_key": "AGE-SECRET-KEY-test",
    }
    body.update(payload_over)
    payload.write_text(json.dumps(body))
    env = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(payload), str(target), str(output)],
        text=True, capture_output=True, env=env, check=False,
    )


def test_adds_a_new_slot_and_writes_ciphertext_only(tmp_path: Path):
    result = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    ciphertext = (tmp_path / "out.enc").read_text()
    assert ciphertext.startswith("ENC\n")
    assert "sk-test-provider" not in ciphertext
    assert "target-jwt" not in ciphertext
    assert "realtime_api_key=[encrypted]" in ciphertext
    assert "admin_email=a@example.com" in ciphertext


def test_adds_the_larry2_sip_signing_slot_without_changing_bootstrap_secrets(tmp_path: Path):
    result = _run(tmp_path, org="larry2", key="phone_sip_webhook_secret")
    assert result.returncode == 0, result.stderr
    ciphertext = (tmp_path / "out.enc").read_text()
    assert "phone_sip_webhook_secret=[encrypted]" in ciphertext
    assert "sk-test-provider" not in ciphertext
    assert "jwt_secret=[encrypted]" in ciphertext
    assert "pg_password=[encrypted]" in ciphertext
    assert "admin_password=[encrypted]" in ciphertext


def test_refuses_a_different_existing_value_without_overwrite(tmp_path: Path):
    result = _run(tmp_path, existing="sk-other-provider-123456789")
    assert result.returncode == 2
    assert "refusing overwrite" in result.stderr
    assert not (tmp_path / "out.enc").exists()
    assert _run(tmp_path / "again", existing="sk-other", overwrite=True).returncode == 0


def test_refuses_unknown_slots_malformed_orgs_and_empty_values(tmp_path: Path):
    assert _run(tmp_path / "a", key="jwt_secret").returncode == 2
    assert _run(tmp_path / "b", org="Larry-1").returncode == 2
    assert _run(tmp_path / "c", value="").returncode == 2
    assert _run(tmp_path / "d", value="sk-with space").returncode == 2


def test_workflow_reads_value_from_named_secret_and_commits_only_ciphertext():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    assert set(workflow["on"]) == {"workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "write"}
    job = workflow["jobs"]["set"]
    assert job["environment"] == "production"
    steps = job["steps"]
    combined = "\n".join(str(step.get("run", "")) for step in steps)
    envs = "\n".join(json.dumps(step.get("env", {})) for step in steps)
    assert "${{ secrets[inputs.source] }}" in envs
    assert "inputs.value" not in WORKFLOW.read_text()
    assert "set-org-secret.py" in combined
    assert 'git add -- "orgs/$ORG/secrets.enc"' in combined
    assert "git push origin HEAD:main" in combined
    assert "$VALUE" not in combined.replace('[[ -n "$VALUE" ]]', "")


def _validate_org(**over):
    spec = importlib.util.spec_from_file_location("set_org_secret", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    body = {"org": "philia", "key": "resource_secret_key", "value": "", "sops_age_key": "AGE-SECRET-KEY-x"}
    body.update(over)
    return mod, body


def test_resource_secret_key_must_be_a_fernet_key():
    import base64
    good = base64.urlsafe_b64encode(os.urandom(32)).decode()
    mod, body = _validate_org(value=good)
    assert mod.validate(body)[1:3] == ("resource_secret_key", good)
    for bad in ("short", base64.urlsafe_b64encode(os.urandom(16)).decode(), "x" * 44):
        mod, body = _validate_org(value=bad)
        with __import__("pytest").raises(mod.SetError):
            mod.validate(body)


def test_resource_secret_key_is_create_only(tmp_path: Path):
    import base64
    key = base64.urlsafe_b64encode(os.urandom(32)).decode()
    other = base64.urlsafe_b64encode(os.urandom(32)).decode()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    _write_fake_sops(fake_bin / "sops")
    target = tmp_path / "in.enc"
    target.write_text(
        "jwt_secret=target-jwt\npg_password=target-pg\nadmin_email=a@example.com\n"
        f"admin_password=target-admin\nresource_secret_key={other}\n"
    )
    payload = tmp_path / "payload.json"
    payload.write_text(json.dumps({"org": "philia", "key": "resource_secret_key", "value": key,
                                   "overwrite": True, "sops_age_key": "AGE-SECRET-KEY-test"}))
    env = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"}
    result = subprocess.run([sys.executable, str(SCRIPT), str(payload), str(target), str(tmp_path / "out.enc")],
                            text=True, capture_output=True, env=env, check=False)
    assert result.returncode == 2
    assert "create-only" in result.stderr
