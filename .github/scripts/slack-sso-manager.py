"""Bounded ola18test-only OLA-18 fixture/proof runner; manager Python 3.6 compatible.

No provider credentials, database passwords or session tokens are printed. The only
database mutation is creating the named member fixture before OAuth, through HIDE's
normal create_user function. Existing passwords, roles and aliases are never changed.
"""
import json
import re
import subprocess
import sys
import time


ACCOUNT = "ola18-slack-20261104@example.invalid"
APP = r'''
import hashlib, json, os, sys
from pathlib import Path
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from hidden_layer.console import auth

try:
    mode = sys.argv[1]
    account = "ola18-slack-20261104@example.invalid"
    conninfo = make_conninfo(host=os.environ["HL_PG_HOST"],
        port=os.environ["HL_PG_PORT"], dbname="hl_ola18test", user="ola18test",
        password=Path("/run/secrets/pg_password").read_text())
    with ConnectionPool(conninfo, kwargs={"row_factory":dict_row,
            "prepare_threshold":None}) as pool:
        pool.wait(timeout=30)
        with pool.connection() as conn:
            before = conn.execute("SELECT count(*) AS n FROM person").fetchone()["n"]
        person = auth.get_user_by_email(pool, account)
        created = False
        if mode == "prepare":
            password = Path("/run/secrets/test_password").read_text()
            if person is None:
                person = auth.create_user(pool, account, password, role="member")
                created = True
            elif (person["role"] != "member" or
                    auth.authenticate(pool, account, password) is None):
                raise RuntimeError("fixture exists but is not this test's member")
        with pool.connection() as conn:
            total = conn.execute("SELECT count(*) AS n FROM person").fetchone()["n"]
            slack_total = conn.execute("SELECT count(*) AS n FROM user_identities "
                "WHERE provider='slack'").fetchone()["n"]
            task_counts = {r["status"]:r["n"] for r in conn.execute(
                "SELECT status, count(*) AS n FROM tasks GROUP BY status").fetchall()}
            aliases = [] if person is None else conn.execute(
                "SELECT kind, external_id FROM user_identities "
                "WHERE person_id=%s AND provider='slack'",(person["id"],)).fetchall()
        report = {"mode":mode,"person_count_before":before,"person_count":total,
            "slack_alias_count":slack_total,"fixture_created":created,
            "background_task_counts":task_counts,
            "fixture":None if person is None else {
                "id":person["id"],"role":person["role"],"status":person["status"],
                "login_enabled":person["login_enabled_at"] is not None,
                "must_change_password":person["must_change_password"],
                "email_unchanged":person["email"] == account,
                "email_verified":person["email_verified_at"] is not None,
                "slack_aliases":[{"kind":a["kind"],
                    "subject_sha256":hashlib.sha256(a["external_id"].encode()).hexdigest()}
                    for a in aliases]}}
        print("OLA18_PROOF " + json.dumps(report),flush=True)
except Exception as exc:
    print("OLA18_CHECK_FAILED " + type(exc).__name__,flush=True)
    sys.exit(2)
'''


def run(args, value=None):
    return subprocess.check_output(args, input=value, universal_newlines=True,
                                   stderr=subprocess.PIPE, timeout=40).strip()


def validate(payload):
    mode = payload.get("mode")
    if mode not in ("inspect", "prepare", "proof"):
        raise ValueError("unsupported mode")
    if not re.match(r"^[0-9]{1,24}$", str(payload.get("run_id", ""))):
        raise ValueError("invalid run identifier")
    if mode != "inspect" and not payload.get("expected_image"):
        raise ValueError("an inspected exact image is required")
    if mode == "prepare" and len(payload.get("password", "")) < 24:
        raise ValueError("a strong fixture password is required")
    return mode


def main(payload):
    mode = validate(payload)
    service = json.loads(run(["docker", "service", "inspect", "ola18test_core"]))[0]
    template = service["Spec"]["TaskTemplate"]
    container = template["ContainerSpec"]
    image = container["Image"]
    if not (image.startswith("ghcr.io/seekmi-technologies/hidden-layer:") or
            image.startswith("ghcr.io/seekmi-technologies/hidden-layer@sha256:")):
        raise ValueError("unexpected ola18test image registry")
    if payload.get("expected_image") and image != payload["expected_image"]:
        raise ValueError("ola18test image changed since inspection")
    env = dict(x.split("=", 1) for x in container.get("Env", []) if "=" in x)
    if env.get("HL_PG_DBNAME") != "hl_ola18test" or env.get("HL_PG_USER") != "ola18test":
        raise ValueError("ola18test database identity mismatch")
    mounts = {s["SecretName"]: s.get("File", {}).get("Name")
              for s in container.get("Secrets", [])}
    if mounts.get("ola18test_pg_password") != "pg_password":
        raise ValueError("ola18test database secret mismatch")
    print("OLA18_SERVICE " + json.dumps({"image":image,
        "public_url":env.get("HL_PUBLIC_URL"),
        "broker_url":env.get("HL_SSO_BROKER_URL"),
        "slack_mounts":sorted(k for k in mounts if "slack_client" in k)}),flush=True)
    name = "ola18-sso-check-" + str(payload["run_id"])
    secret = name + "-password"
    created_service = created_secret = False
    try:
        args = ["docker", "service", "create", "--detach=true", "--name", name,
            "--with-registry-auth", "--restart-condition", "none", "--network", "hl-data",
            "--limit-memory", "256M", "--reserve-memory", "128M",
            "--secret", "source=ola18test_pg_password,target=pg_password",
            "--entrypoint", "python"]
        for constraint in template.get("Placement", {}).get("Constraints", []):
            args += ["--constraint", constraint]
        for key in ("HL_PG_HOST", "HL_PG_PORT", "HL_PG_DBNAME", "HL_PG_USER"):
            args += ["--env", key + "=" + env[key]]
        if mode == "prepare":
            run(["docker", "secret", "create", secret, "-"], payload["password"])
            created_secret = True
            args += ["--secret", "source=" + secret + ",target=test_password"]
        run(args + [image, "-c", APP, mode])
        created_service = True
        for unused in range(75):
            state = run(["docker", "service", "ps", name, "--format", "{{.CurrentState}}"])
            if state.startswith(("Complete", "Failed", "Rejected")):
                logs = run(["docker", "service", "logs", "--raw", name])
                for line in logs.splitlines():
                    if line.startswith(("OLA18_PROOF ", "OLA18_CHECK_FAILED ")):
                        print(line,flush=True)
                if not state.startswith("Complete") or "OLA18_PROOF " not in logs:
                    raise RuntimeError("ola18test proof task failed")
                break
            time.sleep(2)
        else:
            raise RuntimeError("ola18test proof task timed out")
    finally:
        if created_service:
            run(["docker", "service", "rm", name])
        if created_secret:
            # Swarm can take a moment to release the completed task's secret.
            for attempt in range(15):
                try:
                    run(["docker", "secret", "rm", secret])
                    break
                except subprocess.CalledProcessError:
                    if attempt == 14:
                        raise
                    time.sleep(2)


if __name__ == "__main__":
    try:
        main(json.load(sys.stdin))
    except Exception as exc:
        print("OLA18_OPERATOR_FAILED " + type(exc).__name__,file=sys.stderr)
        sys.exit(2)
