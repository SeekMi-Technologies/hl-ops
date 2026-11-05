"""Independent SSO org, capacity, redaction and the existing no-auto-deploy guard."""
import importlib.util
import io
import json
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("ola18_operator",ROOT/".github/scripts/ola18-operator.py")
operator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(operator)


def test_only_the_independent_org_can_be_provisioned():
    assert operator.TARGET == "ola18test"
    operator.validate("preflight","","")
    operator.validate("provision",operator.APPROVED_IMAGE,operator.APPROVED_BUILD)
    for mode,image,sha in [("delete","",""),("provision","untrusted.example/image","b"*40),
            ("provision","ghcr.io/seekmi-technologies/hidden-layer:latest","b"*40),
            ("provision","ghcr.io/seekmi-technologies/hidden-layer@sha256:"+"a"*64,"b"*40)]:
        with pytest.raises(ValueError):operator.validate(mode,image,sha)


def test_test_org_has_auth_and_no_execution_or_voice_admission():
    env = {**os.environ,"HL_PRESENT_SECRETS":"ola18test_pg_password,ola18test_slack_client_id,ola18test_slack_client_secret"}
    result = subprocess.run([__import__('sys').executable,"bin/render.py","ola18test","test:tag"],
        cwd=ROOT,env=env,text=True,capture_output=True,check=True)
    stack = json.loads(result.stdout)
    core = stack["services"]["core"]
    actual = core["environment"]
    assert actual["HL_TENANT_ID"] == actual["HL_PG_USER"] == "ola18test"
    assert actual["HL_PG_DBNAME"] == "hl_ola18test"
    assert actual["HL_PUBLIC_URL"] == "https://ola18test.stevin.app"
    assert actual["HL_AUTH_ENABLED"] == "true"
    for key in ["HL_CODE_EXEC_ENABLED","HL_CODE_EXEC_DEFAULT_ON","HL_CODE_EXEC_BRIDGE_ENABLED",
            "HL_CLI_SANDBOX_ENABLED","HL_WEB_LIVE_ENABLED","HL_PHONE_LIVE_ENABLED",
            "HL_PHONE_VERIFICATION_ENABLED","HL_PHONE_SIP_ENABLED",
            "HL_REALTIME_AUDIO_RECORDING_ENABLED"]:
        assert actual[key] == "false"
    assert "HL_SLACK_CLIENT_SECRET" not in actual
    assert {"source":"ola18test_slack_client_secret","target":"slack_client_secret"} in core["secrets"]


def test_secrets_are_redacted_across_output_fragments():
    output = io.StringIO()
    redacted = operator.Redacted(output,["long-test-secret","short"])
    redacted.write("begin long-test-")
    redacted.write("secret short\npartial long-test-secret")
    redacted.finish()
    assert output.getvalue() == "begin [redacted] [redacted]\npartial [redacted]"


@pytest.mark.parametrize("available,disk,passes",[(3000,5000000,True),(1000,5000000,False),(3000,1000,False)])
def test_capacity_is_read_only_and_requires_real_headroom(available,disk,passes):
    calls = []
    node = {"Spec":{"Role":"worker","Availability":"active","Labels":{"landlock":"true"}},
        "Status":{"State":"ready","Addr":"192.0.2.1"},"Description":{"Hostname":"test-worker"}}
    def command(args):
        calls.append(args)
        if args[0] == "psql":return "200|20"
        if args[:3] == ["docker","node","ls"]:return "nodeid"
        if args[:3] == ["docker","node","inspect"]:return json.dumps([node])
        if args[:3] == ["docker","service","ps"]:return "sandbox-worker"
        if args[0] == "ssh":return f"fs 9999999 1 {disk} 1% /docker\nMem: 8192 100 100 0 0 {available}\n"
        pytest.fail("unexpected capacity action")
    cfg = SimpleNamespace(pg_admin_url="postgresql://test",node_ssh_key_path=Path("key"),node_known_hosts_path=Path("known"),node_ssh_user="operator")
    if passes:assert operator.capacity(cfg,ROOT,SimpleNamespace(command=command)) == ["test-worker"]
    else:
        with pytest.raises(RuntimeError):operator.capacity(cfg,ROOT,SimpleNamespace(command=command))
    assert all(args[0] in {"ssh","docker","psql"} for args in calls)
    assert not any("update" in args or "create" in args for args in calls)
    assert all("-n" in args for args in calls if args[0] == "ssh")


def test_worker_diagnostics_leave_caller_input_intact(tmp_path):
    # An actual child ssh substitute drains stdin unless passed OpenSSH's -n flag.
    ssh = tmp_path/"ssh"
    ssh.write_text("#!/usr/bin/env python3\nimport sys\n"
        "if '-n' not in sys.argv: sys.stdin.read()\n"
        "print('fs 99999999 1 9000000 1% /docker')\n"
        "print('Mem: 8192 100 100 0 0 4000')\n")
    ssh.chmod(0o700)
    driver = '''
import importlib.util,json,subprocess,sys
from pathlib import Path
from types import SimpleNamespace
root=Path(sys.argv[1])
spec=importlib.util.spec_from_file_location('operator',root/'.github/scripts/ola18-operator.py')
operator=importlib.util.module_from_spec(spec);spec.loader.exec_module(operator)
node={'Spec':{'Role':'worker','Availability':'active','Labels':{'landlock':'true'}},'Status':{'State':'ready','Addr':'192.0.2.1'},'Description':{'Hostname':'free-worker'}}
def command(args):
 if args[0]=='psql':return '200|20'
 if args[:3]==['docker','node','ls']:return 'nodeid'
 if args[:3]==['docker','node','inspect']:return json.dumps([node])
 if args[:3]==['docker','service','ps']:return 'sandbox-worker'
 return subprocess.check_output(args,text=True)
cfg=SimpleNamespace(pg_admin_url='test',node_ssh_key_path=Path('key'),node_known_hosts_path=Path('known'),node_ssh_user='test')
operator.capacity(cfg,root,SimpleNamespace(command=command))
assert json.load(sys.stdin)=={'sentinel':'input-must-remain'}
'''
    result = subprocess.run([__import__('sys').executable,"-c",driver,str(ROOT)],
        input=json.dumps({"sentinel":"input-must-remain"}),capture_output=True,text=True,
        env={**os.environ,"PATH":str(tmp_path)+os.pathsep+os.environ['PATH']})
    assert result.returncode == 0,result.stderr


def test_real_multi_org_config_push_selects_no_automatic_deployment(tmp_path):
    # Exercise the production target-resolution shell, not a second implementation.
    workflow = yaml.load((ROOT/".github/workflows/deploy.yml").read_text(),Loader=yaml.BaseLoader)
    script = next(s["run"] for s in workflow["jobs"]["deploy"]["steps"] if s.get("id")=="target")
    def git(*args):return subprocess.check_output(["git",*args],cwd=tmp_path,text=True).strip()
    git("init","-q");git("config","user.name","Test");git("config","user.email","test@example.invalid")
    sandbox = tmp_path/"orgs/sandbox";sandbox.mkdir(parents=True)
    (sandbox/"secrets.enc").write_text("prepared test ciphertext")
    git("add",".");git("commit","-qm","before");before=git("rev-parse","HEAD")
    (sandbox/"secrets.enc").write_text("original ciphertext restored")
    target = tmp_path/"orgs/ola18test";target.mkdir()
    (target/"config.toml").write_text("[env]\n")
    git("add",".");git("commit","-qm","after");after=git("rev-parse","HEAD")
    context = {"github.event_name":"push","github.event.before":before,"github.sha":after}
    script = re.sub(r"\$\{\{\s*(.*?)\s*\}\}",lambda m:context.get(m.group(1),""),script)
    out = tmp_path/"outputs"
    result = subprocess.run(["bash","-c",script],cwd=tmp_path,
        env={**os.environ,"GITHUB_OUTPUT":str(out)},text=True,capture_output=True)
    assert result.returncode == 0,result.stderr
    assert "Multiple orgs changed; dispatch each explicitly" in result.stdout
    assert not out.exists() or out.read_text() == ""
