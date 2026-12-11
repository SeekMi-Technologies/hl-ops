"""Fail-closed contract for the fleet-wide secret setter (shared-secret workflow) — the shared
twin of test_org_secret_set.py."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".github/scripts/set-shared-secret.py"
WORKFLOW = ROOT / ".github/workflows/shared-secret.yml"

_spec = importlib.util.spec_from_file_location("hl_render_sharedsecret", ROOT / "bin" / "render.py")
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


def test_settable_slots_are_shared_secrets_and_never_the_live_key():
    consts = _script_constants()
    # Edge-only shared secrets (edge/stack.yml) are settable but never mounted on a core.
    assert set(consts["SETTABLE"]) <= set(render.SHARED_SECRETS) | render.EDGE_SHARED_SECRETS
    assert "realtime_api_key" not in consts["SETTABLE"]  # create-only via shared-live-secret
    # exa_api_key is deliberately both: the shared key is the fleet default and the org
    # slot stays mounted as the per-org override/migration path.
    assert not set(consts["SETTABLE"]) & set(render.ORG_SECRETS) - {"realtime_api_key", "exa_api_key"}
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
                for secret in (b"app-password-123456789", b"fleet-deepseek", b"fleet-stripe"):
                    out = out.replace(secret, b"[encrypted]")
                sys.stdout.buffer.write(b"ENC\n" + out)
            else:
                raise SystemExit(3)
            """
        ).lstrip()
    )
    path.chmod(0o700)


def _run(tmp_path: Path, *, existing: str = "", overwrite: bool = False,
         document: str | None = None, **payload_over):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(parents=True)
    _write_fake_sops(fake_bin / "sops")
    target = tmp_path / "in.enc"
    output = tmp_path / "out.enc"
    payload = tmp_path / "payload.json"
    if document is None:
        document = ("deepseek_api_key=fleet-deepseek\nstripe_secret_key=fleet-stripe\n"
                    + (f"smtp_password={existing}\n" if existing else ""))
    target.write_text(document)
    body = {
        "key": "smtp_password",
        "value": "app-password-123456789",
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
    assert "app-password" not in ciphertext and "fleet-deepseek" not in ciphertext
    assert "smtp_password=[encrypted]" in ciphertext
    assert "stripe_secret_key=[encrypted]" in ciphertext  # untouched neighbours survive


def test_refuses_a_different_existing_value_without_overwrite(tmp_path: Path):
    result = _run(tmp_path, existing="old-app-password")
    assert result.returncode == 2
    assert "refusing overwrite" in result.stderr
    assert not (tmp_path / "out.enc").exists()
    assert _run(tmp_path / "again", existing="old-app-password", overwrite=True).returncode == 0


def test_refuses_unknown_slots_empty_values_and_an_unbootstrapped_file(tmp_path: Path):
    assert _run(tmp_path / "a", key="realtime_api_key").returncode == 2  # Live key: other path
    assert _run(tmp_path / "b", key="jwt_secret").returncode == 2
    assert _run(tmp_path / "c", value="").returncode == 2
    assert _run(tmp_path / "d", value="with space").returncode == 2
    assert _run(tmp_path / "e", document="stripe_secret_key=fleet-stripe\n").returncode == 2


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
    assert "set-shared-secret.py" in combined
    assert "SHARED_%s" in combined                       # source must be SHARED_<KEY>
    assert "git add -- shared/secrets.enc" in combined
    assert "git push origin HEAD:main" in combined
    assert "$VALUE" not in combined.replace('[[ -n "$VALUE" ]]', "")
    assert "orgs/" not in combined


def _shared_mod():
    spec = importlib.util.spec_from_file_location("set_shared_secret", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_github_private_key_is_accepted_as_one_line_pem_only():
    mod = _shared_mod()
    body = {"key": "github_app_private_key", "sops_age_key": "AGE-SECRET-KEY-x"}
    pem = "-----BEGIN RSA PRIVATE KEY-----\\nMIIEow+/AbC=\\nQUJD\\n-----END RSA PRIVATE KEY-----\\n"
    assert mod.validate({**body, "value": pem})[1] == pem
    assert mod.validate({**body, "value": pem.replace("RSA ", "")})[1]
    for bad in (
        pem.replace("\\n", "\n"),                      # real newlines: dotenv cannot hold them
        pem.replace("END RSA", "END EC"),               # mismatched labels
        "-----BEGIN RSA PRIVATE KEY-----\\n-----END RSA PRIVATE KEY-----",  # no body
        "not a pem",
    ):
        with __import__("pytest").raises(mod.SetError):
            mod.validate({**body, "value": bad})
    # Other slots still refuse whitespace.
    with __import__("pytest").raises(mod.SetError):
        mod.validate({**body, "key": "github_client_secret", "value": "a b"})


def test_github_edge_master_key_must_be_32_bytes_of_hex():
    mod = _shared_mod()
    body = {"key": "github_edge_register_master_key", "sops_age_key": "AGE-SECRET-KEY-x"}
    assert mod.validate({**body, "value": "ab" * 32})[1] == "ab" * 32
    for bad in ("ab" * 31, "AB" * 32, "zz" * 32):
        with pytest.raises(mod.SetError, match="64 lowercase hex"):
            mod.validate({**body, "value": bad})
