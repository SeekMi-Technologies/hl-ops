#!/usr/bin/env python3
"""Audit or enable one existing core, preserving its inspected service specification."""
from __future__ import annotations

import argparse
import copy
import fcntl
import http.client
import json
import os
import re
import shlex
import socket
import subprocess
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

FLAG = "HL_REALTIME_AUDIO_RECORDING_ENABLED"
IMAGE = r"ghcr\.io/seekmi-technologies/hidden-layer(?::[A-Za-z0-9_.-]+)?@sha256:[a-f0-9]{64}"
PUBLIC = {"stevinhk", "stevinus"}
REVISION = "556c8c7495f5"


def command(args, *, merge_output=False, **kwargs):
    result = subprocess.run(args, capture_output=True, text=True, timeout=180, check=False, **kwargs)
    if result.returncode:
        raise RuntimeError(f"{args[0]} failed (exit {result.returncode})")
    return (result.stdout + result.stderr if merge_output else result.stdout).strip()


def inspect(name):
    return json.loads(command(["docker", "service", "inspect", name]))[0]


def environment(spec):
    return dict(row.split("=", 1) for row in spec["TaskTemplate"]["ContainerSpec"].get("Env", []))


def candidate_spec(original, image=None):
    spec = copy.deepcopy(original)
    container = spec["TaskTemplate"]["ContainerSpec"]
    entries = container.get("Env", [])
    if sum(entry.startswith(FLAG + "=") for entry in entries) > 1:
        raise RuntimeError("Duplicate recording setting")
    container["Env"] = [entry for entry in entries if not entry.startswith(FLAG + "=")] + [FLAG + "=true"]
    if image:
        container["Image"] = image
    return spec


def tasks(name):
    ids = command(["docker", "service", "ps", "--no-trunc", "--filter", "desired-state=running", "-q", name]).split()
    return json.loads(command(["docker", "inspect", "--type", "task", *ids])) if ids else []


def readiness(org):
    try:
        req = urllib.request.Request(f"https://{org}.hl.olatech.ai/readyz", headers={"User-Agent": "curl/8.0"})
        with urllib.request.urlopen(req, timeout=10) as response:
            return response.status == 200 and json.load(response).get("status") == "ready"
    except (OSError, ValueError):
        return False


def packaged_capabilities(image):
    return json.loads(command(["docker", "run", "--rm", "--entrypoint", "python", image, "-c",
        ("import json, os; from hidden_layer.config import Settings; "
         "print(json.dumps({'recording': 'realtime_audio_recording_enabled' in Settings.model_fields, "
         "'web_voice': 'web_live_enabled' in Settings.model_fields, "
         "'phone_voice': 'phone_live_enabled' in Settings.model_fields, 'build': os.environ.get('HL_BUILD_SHA')}))")]))


def snapshot(name):
    service = inspect(name)
    spec = service["Spec"]
    env = environment(spec)
    running = tasks(name)
    image = spec["TaskTemplate"]["ContainerSpec"]["Image"]
    expected = spec["Mode"].get("Replicated", {}).get("Replicas", 0)
    return {
        "org": name[:-5], "image": image, "service_recording": env.get(FLAG),
        "web_enabled": env.get("HL_WEB_LIVE_ENABLED"),
        "phone_enabled": env.get("HL_PHONE_LIVE_ENABLED"),
        "phone_mode": env.get("HL_PHONE_ACCESS_MODE", "verified"),
        "ready": readiness(name[:-5]), "expected_tasks": expected,
        "tasks": [{"state": t["Status"]["State"], "image": t["Spec"]["ContainerSpec"]["Image"],
                   "recording": environment({"TaskTemplate": t["Spec"]}).get(FLAG)} for t in running],
        "converged": expected > 0 and len(running) == expected and all(
            t["Status"]["State"] == "running" and t["Spec"]["ContainerSpec"]["Image"] == image
            and environment({"TaskTemplate": t["Spec"]}).get(FLAG) == env.get(FLAG) for t in running),
    }


def upgrade_inventory(org):
    """Read only revision/capability metadata; never return credentials or call content."""
    import sys
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root))
    from bot.config import load
    cfg = load()
    env = environment(inspect(org + "_core")["Spec"])
    if env.get("HL_PG_USER") != org or env.get("HL_PG_DBNAME") != "hl_" + org:
        raise RuntimeError("Audit database identity mismatch")
    plain = command(["sops", "--decrypt", "--input-type", "dotenv", "--output-type", "dotenv",
                     str(root / "orgs" / org / "secrets.enc")], env={**os.environ, "SOPS_AGE_KEY": cfg.age_key})
    fields = dict(line.split("=", 1) for line in plain.splitlines() if "=" in line and not line.startswith("#"))
    heads = database(cfg, org, env, fields["pg_password"], "SELECT version_num FROM alembic_version ORDER BY version_num").splitlines()
    if any(not re.fullmatch(r"[a-f0-9]{12}", head) for head in heads):
        raise RuntimeError("Unrecognized schema revision")
    command(["docker", "login", "ghcr.io", "--username", cfg.ghcr_user, "--password-stdin"], input=cfg.ghcr_token)
    image = inspect(org + "_core")["Spec"]["TaskTemplate"]["ContainerSpec"]["Image"]
    return {"schema_heads": heads, "packaged_capabilities": packaged_capabilities(image)}


def database(cfg, org, env, password, query):
    return command(["psql", "-XqAt", "-h", env["HL_PG_HOST"], "-p", env["HL_PG_PORT"],
                    "-U", env["HL_PG_USER"], "-d", env["HL_PG_DBNAME"], "-v", "ON_ERROR_STOP=1", "-c", query],
                   env={**os.environ, "PGPASSWORD": password, "PGCONNECT_TIMEOUT": "10"})


@contextmanager
def fence(env, password, public):
    tables = ["phone_live_calls"] + (["public_phone_calls"] if public else [])
    # The member table also admits browser sessions. SHARE blocks new admissions,
    # while allowing the runtime's reads/readiness until the replacement converges.
    query = "SELECT count(*) FROM phone_live_calls WHERE (state='admitted' AND expires>now()) OR (state='streaming' AND ended IS NULL)"
    if public:
        query += " UNION ALL SELECT count(*) FROM public_phone_calls WHERE (state='admitted' AND expires>now()) OR (state='streaming' AND started+interval '600 seconds'>now())"
    proc = subprocess.Popen(["psql", "-XqAt", "-h", env["HL_PG_HOST"], "-p", env["HL_PG_PORT"],
                             "-U", env["HL_PG_USER"], "-d", env["HL_PG_DBNAME"], "-v", "ON_ERROR_STOP=1"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            env={**os.environ, "PGPASSWORD": password, "PGCONNECT_TIMEOUT": "10"})
    try:
        proc.stdin.write("BEGIN; SET LOCAL lock_timeout='10s'; SET LOCAL statement_timeout='20s'; "
                         "SET LOCAL idle_in_transaction_session_timeout='15min'; LOCK TABLE " +
                         ",".join(tables) + " IN SHARE MODE; " + query + ";\n")
        proc.stdin.flush()
        for _ in tables:
            if proc.stdout.readline().strip() != "0" or proc.poll() is not None:
                raise RuntimeError("Calls active or admission fence unavailable; no restart performed")

        def check():
            proc.stdin.write("SELECT count(*) FROM pg_locks WHERE pid=pg_backend_pid() "
                             "AND mode='ShareLock' AND granted AND relation IN (" +
                             ",".join("'" + table + "'::regclass" for table in tables) + ");\n")
            proc.stdin.flush()
            if proc.stdout.readline().strip() != str(len(tables)) or proc.poll() is not None:
                raise RuntimeError("Admission fence lost")
        check()
        yield check
    finally:
        try:
            proc.communicate("ROLLBACK;\n", timeout=10)
        except (subprocess.TimeoutExpired, BrokenPipeError):
            proc.kill()
            proc.communicate()


class Docker(http.client.HTTPConnection):
    def __init__(self):
        super().__init__("localhost", timeout=60)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(60)
        self.sock.connect("/var/run/docker.sock")


def update(service, spec, cfg):
    import base64
    conn = Docker()
    try:
        auth = base64.urlsafe_b64encode(json.dumps({"username": cfg.ghcr_user, "password": cfg.ghcr_token,
                                                   "serveraddress": "ghcr.io"}).encode()).decode()
        conn.request("POST", f"/v1.41/services/{service['ID']}/update?version={service['Version']['Index']}",
                     json.dumps(spec), {"Content-Type": "application/json", "X-Registry-Auth": auth})
        response = conn.getresponse()
        response.read()
        if response.status != 200:
            raise RuntimeError(f"Service compare-and-swap rejected (HTTP {response.status})")
    finally:
        conn.close()


def enable(cfg, root, org, expected, image, build):
    if not re.fullmatch(r"[a-z][a-z0-9]*", org) or not (root / "orgs" / org / "config.toml").is_file():
        raise RuntimeError("Unknown org")
    if not re.fullmatch(IMAGE, expected):
        raise RuntimeError("Exact current image digest required")
    if org in PUBLIC and not image:
        raise RuntimeError("Public recording requires its reviewed compatible image and build")
    if org in PUBLIC and not cfg.node_ssh_key_path:
        raise RuntimeError("Public recording requires the configured runtime diagnostics key")
    if image and (org not in PUBLIC or not re.fullmatch(IMAGE, image) or not re.fullmatch(r"[a-f0-9]{40}", build)):
        raise RuntimeError("Only reviewed public images may be upgraded")
    service = inspect(org + "_core")
    original = service["Spec"]
    env = environment(original)
    identity = env.get("HL_ORG", env.get("LANGFUSE_TRACING_ENVIRONMENT"))
    if (original["TaskTemplate"]["ContainerSpec"]["Image"] != expected or identity != org
            or env.get("HL_TENANT_ID") != org or env.get("HL_PG_USER") != org
            or env.get("HL_PG_DBNAME") != "hl_" + org):
        raise RuntimeError("Current image or identity changed")
    if original["Mode"].get("Replicated", {}).get("Replicas") != 1:
        raise RuntimeError("Expected one existing replica")
    endpoint = command(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"])
    if endpoint != "unix:///var/run/docker.sock" or os.environ.get("DOCKER_HOST", endpoint) != endpoint:
        raise RuntimeError("Recording update requires the local fleet manager socket")
    command(["docker", "login", "ghcr.io", "--username", cfg.ghcr_user, "--password-stdin"], input=cfg.ghcr_token)
    probe_image = image or expected
    supported = command(["docker", "run", "--rm", "--entrypoint", "python", probe_image, "-c",
                         ("from hidden_layer.config import Settings; "
                         "print(int('realtime_audio_recording_enabled' in Settings.model_fields))")])
    if supported != "1":
        raise RuntimeError("Running image has no voice recording implementation; application upgrade requires separate preflight")
    import sys
    sys.path.insert(0, str(root))
    # Decrypt only this org; never emit plaintext, including subprocess failures.
    plaintext = command(["sops", "--decrypt", "--input-type", "dotenv", "--output-type", "dotenv",
                         str(root / "orgs" / org / "secrets.enc")], env={**os.environ, "SOPS_AGE_KEY": cfg.age_key})
    fields = dict(line.split("=", 1) for line in plaintext.splitlines() if "=" in line and not line.startswith("#"))
    password = fields["pg_password"]
    if image:
        actual = command(["docker", "run", "--rm", "--entrypoint", "python", image,
                          "-c", "import os; print(os.environ['HL_BUILD_SHA'])"])
        if actual != build:
            raise RuntimeError("Candidate build SHA mismatch")
        pgargs = [arg for key in ("HL_PG_HOST", "HL_PG_PORT", "HL_PG_USER", "HL_PG_DBNAME") for arg in ("-e", key + "=" + env[key])]
        args = ["docker", "run", "--rm", "--network", "hl-data", *pgargs, "-e", "HL_PG_PASSWORD",
                "-e", "PGOPTIONS=-c lock_timeout=10s -c statement_timeout=120s", image]
        pg_env = {**os.environ, "HL_PG_PASSWORD": password}
        plan = command([*args, "db-plan"], env=pg_env)
        if not re.search(r"^pending=[01] downtime=0 head=" + REVISION + r"\s*$", plan, re.MULTILINE):
            raise RuntimeError("Migration is outside reviewed public audio revision")
        if "pending=1 " in plan:
            before = database(cfg, org, env, password, "SELECT version_num FROM alembic_version")
            if before != "1b4822a591e8":
                raise RuntimeError("Unexpected pre-migration revision")
            command(["bash", str(root / "bin/db-backup.sh"), org, expected],
                    env={**os.environ, **{k: env[k] for k in ("HL_PG_HOST", "HL_PG_PORT", "HL_PG_USER", "HL_PG_DBNAME")},
                         "HL_PG_PASSWORD": password, "SOPS_AGE_KEY": cfg.age_key, "HL_FLEET_LOCK_HELD": "1"})
            command([*args, "db-upgrade"], env=pg_env)
        if database(cfg, org, env, password, "SELECT version_num FROM alembic_version") != REVISION:
            raise RuntimeError("Public migration head mismatch")
    target = candidate_spec(original, image)
    with fence(env, password, org in PUBLIC) as check:
        check()
        if inspect(org + "_core")["Version"] != service["Version"]:
            raise RuntimeError("Service changed during preflight")
        update(service, target, cfg)
        for _ in range(90):
            check()
            current = inspect(org + "_core")
            state = current.get("UpdateStatus", {}).get("State", "")
            if state in {"paused", "rollback_paused", "rollback_completed", "rollback_started"}:
                raise RuntimeError("Recording rollout failed: " + state)
            if current["Spec"] != target:
                raise RuntimeError("Unexpected concurrent service mutation")
            result = snapshot(org + "_core")
            # All desired tasks have passed Docker health and use the new spec; Swarm
            # may continue its observation window after the old task has exited.
            if result["converged"] and result["ready"] and state in {"", "completed", "updating"}:
                print(json.dumps(result), flush=True)
                return
            time.sleep(5)
        raise RuntimeError("Recording rollout convergence timed out")


def verify_public_audio(cfg, root, org, image, build):
    running = tasks(org + "_core")
    if org not in PUBLIC or len(running) != 1:
        raise RuntimeError("Public audio probe requires one running public task")
    task = running[0]
    container = task["Spec"]["ContainerSpec"]
    cid = task["Status"].get("ContainerStatus", {}).get("ContainerID", "")
    entry = container.get("Command", [])
    if (task["Status"]["State"] != "running" or container["Image"] != image
            or not re.fullmatch(r"[a-f0-9]{64}", cid)
            or not entry or not any("hl-entry" in part for part in entry)):
        raise RuntimeError("Public audio probe task identity or secret entry shim mismatch")
    node = json.loads(command(["docker", "node", "inspect", task["NodeID"]]))[0]
    remote = shlex.join(["docker", "exec", "-i", cid, *entry, "python", "-", org, build])
    result = subprocess.run(["ssh", "-i", str(cfg.node_ssh_key_path), "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
        "-o", "StrictHostKeyChecking=accept-new", "-o", "UserKnownHostsFile=" + str(cfg.node_known_hosts_path),
        f"{cfg.node_ssh_user}@{node['Status']['Addr']}", remote],
        input=(root / ".github/scripts/verify-public-audio.py").read_text(),
        capture_output=True, text=True, timeout=240, check=False)
    if result.returncode:
        print(json.dumps({"org": org, "audio_verification": "failed",
                          "error_types": sorted(set(re.findall(r"\b[A-Za-z_]+(?:Error|Exception)\b", result.stderr)))}), flush=True)
        raise RuntimeError("Public audio verification failed; recording deployment remains available")
    summary = json.loads(result.stdout.strip().splitlines()[-1])
    if (summary.get("org") != org or summary.get("kind") != "synthetic_audio_verification"
            or summary.get("audio_segments") != 3 or summary.get("audio_exported") != 3
            or not summary.get("checksum_verified") or not summary.get("public_isolation_verified")):
        raise RuntimeError("Public audio verification summary mismatch")
    print(json.dumps(summary), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["audit", "enable"])
    parser.add_argument("--org", default="")
    parser.add_argument("--expected", default="")
    parser.add_argument("--image", default="")
    parser.add_argument("--build", default="")
    args = parser.parse_args()
    if args.mode == "audit":
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from bot.config import load
        cfg = load()
        command(["docker", "login", "ghcr.io", "--username", cfg.ghcr_user, "--password-stdin"], input=cfg.ghcr_token)
        capabilities = {}
        names = command(["docker", "service", "ls", "--format", "{{.Name}}"]).splitlines()
        selected = sorted(n for n in names if n.endswith("_core") and (not args.org or n == args.org + "_core"))
        if not selected:
            raise RuntimeError("No matching online core")
        for name in selected:
            result = snapshot(name)
            if args.org:
                logs = command(["docker", "service", "logs", "--raw", "--tail", "100", name], merge_output=True)
                result["recent_error_types"] = sorted(set(re.findall(r"\b[A-Za-z_]+(?:Error|Exception)\b", logs)))
                result["recording_settings_refused"] = "Audio recording requires" in logs
                result["update_state"] = inspect(name).get("UpdateStatus", {}).get("State", "")
                result.update(upgrade_inventory(args.org))
            else:
                image = result["image"]
                if image not in capabilities:
                    capabilities[image] = packaged_capabilities(image)
                result["packaged_capabilities"] = capabilities[image]
            print(json.dumps(result), flush=True)
        return
    root = Path(__file__).resolve().parents[2]
    import sys
    sys.path.insert(0, str(root))
    from bot.config import load
    with open("/opt/hl-fleet/.fleet-op.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cfg = load()
        enable(cfg, root, args.org, args.expected, args.image, args.build)
        if args.org in PUBLIC:
            verify_public_audio(cfg, root, args.org, args.image, args.build)


if __name__ == "__main__":
    main()
