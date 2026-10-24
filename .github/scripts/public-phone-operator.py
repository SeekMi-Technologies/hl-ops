#!/usr/bin/env python3
"""Scoped public-demo onboarding inside an isolated fleet-operator bundle."""
from __future__ import annotations

import argparse
import asyncio
import base64
import dataclasses
import hashlib
import hmac
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
import urllib.error
import uuid
from pathlib import Path

import tomllib

TARGETS = {"stevinhk", "stevinus"}
OWNERSHIP_DIR = Path("/opt/hl-fleet/public-phone/ownership")
IMAGE_RE = r"ghcr\.io/seekmi-technologies/hidden-layer@sha256:[a-f0-9]{64}"
log = logging.getLogger("public_phone_operator")


def command(args, *, merge_output=False, **kwargs):
    done = subprocess.run(args, capture_output=True, text=True, check=False, **kwargs)
    if done.returncode:
        category = next((label for needle, label in (
            ("could not translate host name", "DNS"), ("Connection refused", "connection refused"),
            ("password authentication failed", "authentication"), ("No such file or directory", "missing local socket/file"),
            ("timeout expired", "timeout"), ("permission denied", "permission"),
        ) if needle.lower() in done.stderr.lower()), "unspecified")
        raise RuntimeError(f"{args[0]} failed (exit {done.returncode}; {category})")
    return done.stdout + done.stderr if merge_output else done.stdout


def decrypt(path, env):
    text = command(["sops", "--decrypt", "--input-type", "dotenv", "--output-type", "dotenv", str(path)], env=env)
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line and not line.startswith("#"))


def service_versions():
    ids = command(["docker", "service", "ls", "-q"]).split()
    if not ids:
        raise RuntimeError("No fleet services found")
    return {s["Spec"]["Name"]: s["Version"]["Index"] for s in json.loads(command(["docker", "service", "inspect", *ids]))}


def preserve_others(before, allowed):
    after = service_versions()
    changed = [name for name, version in before.items() if name not in allowed and after.get(name) != version]
    if changed:
        raise RuntimeError("Unexpected service changes: " + ",".join(changed))
    print("Other fleet service versions are unchanged", flush=True)


def guard_shared(root, env):
    """Narrow only this disposable bundle; canonical fleet files remain untouched."""
    embedder = root / "bin/embedder.sh"
    original = embedder.read_text().split("\n", 1)[1]
    embedder.write_text('''#!/usr/bin/env bash
docker() {
  case "${1:-} ${2:-}" in
    'network inspect'|'service inspect'|'node ls') command docker "$@" ;;
    *) echo "Public-phone deploy refuses shared embedder mutation" >&2; return 1 ;;
  esac
}
''' + original)
    secrets = root / "bin/secrets.sh"
    canonical = root / "bin/secrets.canonical.sh"
    canonical.write_text(secrets.read_text())
    # Shared credentials must already exist. Never call shared materialization/rotation.
    secrets.write_text('''#!/usr/bin/env bash
set -euo pipefail
case "${1:-}" in
  shared|shared-live)
    for name in deepseek_api_key realtime_api_key; do
      docker secret inspect "$name" >/dev/null
    done
    exit 0 ;;
  org)
    [[ "${2:-}" == stevinhk || "${2:-}" == stevinus ]] || exit 2 ;;
  *) exit 2 ;;
esac
source "$(dirname "${BASH_SOURCE[0]}")/secrets.canonical.sh"
''')
    base = tomllib.loads((root / "base.toml").read_text())
    command(["bash", str(embedder), base["fleet"]["embedder_image"]], env=env)
    command(["bash", str(secrets), "shared"], env=env)


def ownership_guard(cfg, root, org, image, fields):
    """Refuse preexisting names; resume only an operation with our original random keys."""
    marker_dir = OWNERSHIP_DIR
    marker_dir.mkdir(parents=True, exist_ok=True)
    marker = marker_dir / (org + ".json")
    identity = {"org": org, "image": image, "credential_fingerprint": hashlib.sha256(
        (fields["pg_password"] + ":" + fields["jwt_secret"]).encode()).hexdigest()}
    services = service_versions()
    query = ("SELECT json_build_object('database', (SELECT pg_get_userbyid(datdba) FROM pg_database "
             f"WHERE datname='hl_{org}'), 'role', (SELECT rolname FROM pg_roles WHERE rolname='{org}'), "
             "'privileged', (SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication "
             f"OR EXISTS (SELECT 1 FROM pg_auth_members WHERE member=r.oid) FROM pg_roles r WHERE rolname='{org}'));" )
    occupied = json.loads(command(["psql", "-At", "-d", cfg.pg_admin_url, "-v", "ON_ERROR_STOP=1", "-c", query],
                                 env={**os.environ, "PGCONNECT_TIMEOUT": "10"}))
    secret_names = command(["docker", "secret", "ls", "--format", "{{.Name}}"]).splitlines()
    present_services = [name for name in services if name.startswith(org + "_")]
    present_secrets = [name for name in secret_names if name.startswith(org + "_")]
    if marker.exists():
        if json.loads(marker.read_text()) != identity:
            raise RuntimeError("Existing onboarding ownership record does not match")
        if occupied["database"] not in (None, org) or occupied["privileged"]:
            raise RuntimeError("Existing database/role does not match isolated ownership")
        if occupied["role"]:
            command(["psql", "-h", cfg.pg_host, "-p", cfg.pg_port, "-U", org,
                     "-d", f"hl_{org}" if occupied["database"] else "postgres", "-At", "-c", "SELECT 1"],
                    env={**os.environ, "PGPASSWORD": fields["pg_password"]})
        for name in present_services:
            if name != org + "_core":
                raise RuntimeError("Unexpected service in the org namespace")
            current = json.loads(command(["docker", "service", "inspect", name]))[0]
            if current["Spec"]["TaskTemplate"]["ContainerSpec"]["Image"] != image:
                raise RuntimeError("Existing core has an unexpected image")
        return
    if occupied["database"] or occupied["role"] or present_services or present_secrets:
        raise RuntimeError("Org namespace is occupied without this operation's ownership record")
    # Exclusive creation fences two first attempts before either creates a role/database.
    fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(identity, handle, sort_keys=True)


def verify_tasks(service_name, image, *, config_name=None, replicas=1):
    """A public readyz may be served by an old task; check Swarm's actual task specs."""
    for _ in range(60):
        service = json.loads(command(["docker", "service", "inspect", service_name]))[0]
        state = service.get("UpdateStatus", {}).get("State", "")
        if state in {"paused", "rollback_started", "rollback_paused", "rollback_completed"}:
            raise RuntimeError("Service rollout did not converge: " + state)
        if service["Spec"]["TaskTemplate"]["ContainerSpec"]["Image"] != image:
            raise RuntimeError("Service desired image mismatch")
        task_ids = command(["docker", "service", "ps", "--no-trunc", "--filter", "desired-state=running", "-q", service_name]).split()
        tasks = json.loads(command(["docker", "inspect", "--type", "task", *task_ids])) if task_ids else []
        desired = service["Spec"]["Mode"]["Replicated"]["Replicas"]
        good = desired == replicas and len(tasks) == replicas and state in {"", "completed"}
        for task in tasks:
            container = task["Spec"]["ContainerSpec"]
            good = good and task["Status"]["State"] == "running" and container["Image"] == image
            if config_name:
                good = good and any(c.get("ConfigName") == config_name for c in container.get("Configs", []))
        if good:
            print(f"Verified {service_name}: {replicas} running tasks at the exact image/config")
            return
        time.sleep(5)
    raise RuntimeError("Service task convergence timed out")


def public_json(org, path):
    req = urllib.request.Request(f"https://{org}.hl.olatech.ai/{path}", headers={"User-Agent": "curl/8.0"})
    with urllib.request.urlopen(req, timeout=10) as response:
        return json.load(response)


def router_spec(root, image):
    path = root / "services/public-sip/router.py"
    config_name = "public_sip_" + hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    return {
        "services": {"router": {
            "image": image,
            "entrypoint": ["python", "-m", "uvicorn"],
            "command": ["router:app_factory", "--factory", "--app-dir", "/router", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"],
            "read_only": True,
            "environment": {"PYTHONDONTWRITEBYTECODE": "1"},
            "networks": ["traefik"],
            "configs": [{"source": config_name, "target": "/router/router.py"}],
            "secrets": [{"source": "acme_phone_sip_webhook_secret", "target": "phone_sip_webhook_secret"}],
            "healthcheck": {"test": ["CMD", "curl", "-fsS", "http://localhost:8080/readyz"], "interval": "10s", "timeout": "5s", "retries": 3},
            "deploy": {"replicas": 2,
                "placement": {"constraints": ["node.role==worker", "node.labels.landlock==true"], "max_replicas_per_node": 1},
                "resources": {"limits": {"memory": "256M"}, "reservations": {"memory": "128M"}},
                "update_config": {"order": "start-first", "failure_action": "rollback", "monitor": "60s"},
                "labels": {"traefik.enable": "true", "traefik.http.routers.publicsip.rule": "Host(`sip.hl.olatech.ai`)",
                    "traefik.http.routers.publicsip.entrypoints": "websecure", "traefik.http.routers.publicsip.tls": "true",
                    "traefik.http.services.publicsip.loadbalancer.server.port": "8080"}},
        }},
        "networks": {"traefik": {"external": True, "name": "traefik-public"}},
        "configs": {config_name: {"file": str(path)}},
        "secrets": {"acme_phone_sip_webhook_secret": {"external": True}},
    }


def preflight(cfg, root):
    sys.path.insert(0, str(root / "bin"))
    import render
    problem = render.pg_budget(root)
    if problem:
        raise RuntimeError(problem)
    nodes = json.loads(command(["docker", "node", "inspect", *command(["docker", "node", "ls", "-q"]).split()]))
    for node in nodes:
        if node["Spec"].get("Labels", {}).get("landlock") != "true":
            continue
        host = node["Description"]["Hostname"]
        if not cfg.node_ssh_key_path:
            raise RuntimeError("Worker diagnostics key is unavailable")
        raw = command(["ssh", "-i", str(cfg.node_ssh_key_path), "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                       "-o", "StrictHostKeyChecking=accept-new", "-o", "UserKnownHostsFile=" + str(cfg.node_known_hosts_path),
                       f"{cfg.node_ssh_user}@{node['Status']['Addr']}",
                       "df -Pk /var/lib/docker | tail -1; free -m | head -2"])
        print(host + " " + raw.strip(), flush=True)
    print("Postgres configuration budget fits", flush=True)


def verify_routes(cfg, secret):
    """Authenticated malformed notifications stop before call admission or provider actions."""
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    def post(org, path, raw, headers):
        request = urllib.request.Request(f"https://{org}.hl.olatech.ai/{path}", data=raw,
            headers={"User-Agent": "curl/8.0", "Content-Type": "application/json", **headers})
        try:
            with opener.open(request, timeout=10) as response:
                return response.status
        except urllib.error.HTTPError as exc:
            return exc.code
    started = str(int(time.time()))
    key = base64.b64decode(secret.removeprefix("whsec_"), validate=True)
    for org in ("acme", "stevinhk", "stevinus"):
        # Deliberately no admission capability: normalization returns 422 before dispatch.
        headers = [] if org == "acme" else [{"name": "x-hl-org", "value": org}]
        raw = json.dumps({"type": "live.transport.incoming", "data": {
            "type": "sip", "session_id": "probe_" + uuid.uuid4().hex,
            "sip_headers": headers}}).encode()
        stamp, event_id = str(int(time.time())), "probe_" + uuid.uuid4().hex
        digest = hmac.new(key, event_id.encode() + b"." + stamp.encode() + b"." + raw, hashlib.sha256).digest()
        signed = {"webhook-id": event_id, "webhook-timestamp": stamp,
                  "webhook-signature": "v1," + base64.b64encode(digest).decode()}
        if post(org, "webhook/live_sip", raw, {}) != 401:
            raise RuntimeError("Unsigned callback was not rejected: " + org)
        if post(org, "webhook/live_sip", raw, signed) != 422:
            raise RuntimeError("Signed callback did not reach normalization: " + org)
        if post("sip", "webhook/live_sip", raw, signed) != 502:
            raise RuntimeError("Router did not propagate downstream rejection: " + org)
        print("Verified direct signature and router rejection path: " + org, flush=True)
    if post("sip", "webhook/live_sip", b"{}", {}) != 401:
        raise RuntimeError("Router did not reject unsigned callback")
    logs = command(["docker", "service", "logs", "--since", started, "publicsip_router"], merge_output=True)
    # Docker sends service stderr to stderr; inspect both without emitting payloads.
    if not all(f"org={org} status=422" in logs for org in ("acme", "stevinhk", "stevinus")):
        raise RuntimeError("Router logs do not confirm all three authenticated destinations")
    result = command(["psql", "-At", "-d", cfg.pg_admin_url, "-v", "ON_ERROR_STOP=1", "-c",
        "SELECT has_database_privilege('stevinhk','hl_stevinus','CONNECT'), "
        "has_database_privilege('stevinus','hl_stevinhk','CONNECT');"],
        env={**os.environ, "PGCONNECT_TIMEOUT": "10"}).strip()
    if result != "f|f":
        raise RuntimeError("Public database cross-connect isolation failed")
    print("Verified reciprocal demo database isolation; no call was admitted", flush=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("mode", choices=("prepare", "preflight", "provision", "router", "verify"))
    p.add_argument("org", choices=sorted(TARGETS))
    p.add_argument("image")
    p.add_argument("build_sha")
    args = p.parse_args()
    if not re.fullmatch(IMAGE_RE, args.image) or not re.fullmatch(r"[a-f0-9]{40}", args.build_sha):
        raise SystemExit("Immutable image and full build SHA required")
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root))
    from bot import config, images, provisioner
    cfg = dataclasses.replace(config.load(), repo_dir=root)
    if cfg.dry_run:
        raise SystemExit("Production operator cannot be a dry run")
    env = {**os.environ, "SOPS_AGE_KEY": cfg.age_key}
    enc = root / "orgs" / args.org / "secrets.enc"
    fields = decrypt(enc, env)
    peer = decrypt(root / "orgs" / (TARGETS - {args.org}).pop() / "secrets.enc", env)
    if any(not fields.get(k) or fields[k] == peer.get(k) for k in ("jwt_secret", "pg_password", "admin_password")):
        raise SystemExit("Independent org credentials required")
    if args.mode == "prepare":
        source = decrypt(root / "orgs/acme/secrets.enc", env)
        for key in ("twilio_auth_token", "phone_sip_webhook_secret"):
            if not source.get(key):
                raise SystemExit(f"Source lacks {key}")
            if fields.get(key) and fields[key] != source[key]:
                raise SystemExit(f"Refusing to replace existing {key}")
            fields[key] = source[key]
        plain = "".join(f"{k}={v}\n" for k, v in fields.items())
        cipher = command(["sops", "--encrypt", "--filename-override", f"orgs/{args.org}/secrets.plain.env",
                          "--input-type", "dotenv", "--output-type", "dotenv", "/dev/stdin"], input=plain, env=env, cwd=root)
        enc.write_text(cipher)
        sys.stdout.write(cipher)
        return
    if args.mode == "preflight":
        preflight(cfg, root)
        return
    for key in ("twilio_auth_token", "phone_sip_webhook_secret"):
        if not fields.get(key):
            raise SystemExit(f"Prepare missing {key} first")
    if args.mode == "verify":
        verify_routes(cfg, fields["phone_sip_webhook_secret"])
        return
    registry = json.loads(sys.stdin.read(16385))
    if set(registry) != {"GHCR_USER", "GHCR_TOKEN"} or not all(isinstance(v, str) and v for v in registry.values()):
        raise SystemExit("Per-run registry credentials required")
    cfg = dataclasses.replace(cfg, ghcr_user=registry["GHCR_USER"], ghcr_token=registry["GHCR_TOKEN"])
    with tempfile.TemporaryDirectory(prefix="registry-", dir=root) as registry_home:
        os.environ["HOME"] = registry_home
        os.environ["DOCKER_CONFIG"] = str(Path(registry_home) / ".docker")
        logging.basicConfig(level=logging.INFO, stream=sys.stdout)
        asyncio.run(images.verify_pullable(cfg, args.image))
        command(["docker", "pull", args.image])
        actual = command(["docker", "run", "--rm", "--entrypoint", "python", args.image,
                          "-c", "import os; print(os.environ['HL_BUILD_SHA'])"]).strip()
        if actual != args.build_sha:
            raise SystemExit("Image does not match reviewed code SHA")
        before = service_versions()
        allowed = {f"{args.org}_core"} if args.mode == "provision" else {"publicsip_router"}
        try:
            if args.mode == "router":
                for org in TARGETS:
                    if public_json(org, "version").get("build") != args.build_sha:
                        raise RuntimeError("Public org build is not ready")
                    public_json(org, "readyz")
                spec = router_spec(root, args.image)
                command(["docker", "stack", "deploy", "--with-registry-auth", "-c", "-", "publicsip"], input=json.dumps(spec))
                config_name = next(iter(spec["configs"]))
                verify_tasks("publicsip_router", args.image, config_name="publicsip_" + config_name, replicas=2)
                for _ in range(30):
                    try:
                        if public_json("sip", "readyz").get("ready"):
                            print("SIP router ready; provider webhook has NOT been switched")
                            break
                    except Exception as exc:
                        log.info("Waiting for router readiness: %s", type(exc).__name__)
                    time.sleep(5)
                else:
                    raise RuntimeError("SIP router readiness timed out")
            else:
                ownership_guard(cfg, root, args.org, args.image, fields)
                guard_shared(root, env)
                asyncio.run(provisioner.provision(cfg, args.org, args.image, lambda stage: print("stage=" + stage, flush=True)))
                verify_tasks(f"{args.org}_core", args.image)
                command(["psql", "-d", cfg.pg_admin_url, "-v", "ON_ERROR_STOP=1", "-c",
                         f'REVOKE CONNECT ON DATABASE "hl_{args.org}" FROM PUBLIC;'],
                        env={**os.environ, "PGCONNECT_TIMEOUT": "10"})
                with_env = {**os.environ, "PGPASSWORD": fields["pg_password"]}
                query = "SELECT role FROM person WHERE email='ziyue.yin908@gmail.com'; SELECT version_num FROM alembic_version;"
                result = command(["psql", "-h", cfg.pg_host, "-p", cfg.pg_port, "-U", args.org, "-d", f"hl_{args.org}", "-At", "-v", "ON_ERROR_STOP=1", "-c", query], env=with_env).splitlines()
                if result != ["owner", "36e0edf4a38a"]:
                    raise RuntimeError("Bootstrap owner or schema head mismatch")
                public_json(args.org, "readyz")
                if public_json(args.org, "version").get("build") != args.build_sha:
                    raise RuntimeError("Public build mismatch")
                print(f"Verified {args.org} independent database, owner, schema, readiness and build")
        finally:
            preserve_others(before, allowed)


if __name__ == "__main__":
    main()
