#!/usr/bin/env python3
"""Scoped public-demo onboarding inside an isolated fleet-operator bundle."""
from __future__ import annotations

import argparse
import asyncio
import base64
import dataclasses
import copy
import http.client
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import urllib.error
import uuid
from contextlib import contextmanager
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


def verify_tasks(service_name, image, *, config_name=None, replicas=1, restored=False):
    """A public readyz may be served by an old task; check Swarm's actual task specs."""
    deadline = time.monotonic() + 300
    for _ in range(60):
        if time.monotonic() >= deadline:
            break
        service = json.loads(command(["docker", "service", "inspect", service_name], timeout=15))[0]
        state = service.get("UpdateStatus", {}).get("State", "")
        if state in {"paused", "rollback_paused"} or (state in {"rollback_started", "rollback_completed"} and not restored):
            raise RuntimeError("Service rollout did not converge: " + state)
        if service["Spec"]["TaskTemplate"]["ContainerSpec"]["Image"] != image:
            raise RuntimeError("Service desired image mismatch")
        task_ids = command(["docker", "service", "ps", "--no-trunc", "--filter", "desired-state=running", "-q", service_name], timeout=15).split()
        tasks = json.loads(command(["docker", "inspect", "--type", "task", *task_ids], timeout=15)) if task_ids else []
        desired = service["Spec"]["Mode"]["Replicated"]["Replicas"]
        good = desired == replicas and len(tasks) == replicas and state in ({"", "completed", "rollback_completed"} if restored else {"", "completed"})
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


class LocalDockerConnection(http.client.HTTPConnection):
    """Use the fleet operator's existing local Docker socket, with no SDK dependency."""
    def __init__(self):
        super().__init__("localhost", timeout=90)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect("/var/run/docker.sock")


class DockerAPIError(RuntimeError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"Docker Engine API failed (HTTP {status})")


def docker_api(method, path, *, body=None, registry=None):
    conn = LocalDockerConnection()
    headers = {"Content-Type": "application/json"}
    if registry is not None:
        headers["X-Registry-Auth"] = base64.urlsafe_b64encode(json.dumps(registry).encode()).decode()
    try:
        conn.request(method, path, body=json.dumps(body).encode() if body is not None else None,
                     headers=headers)
        response = conn.getresponse()
        if response.status != 200:
            # Engine errors may contain service configuration; emit only the status.
            raise DockerAPIError(response.status)
        raw = response.read(1024 * 1024)
        return json.loads(raw) if raw else {}
    finally:
        conn.close()


class DockerUpdateUncertain(RuntimeError):
    """A mutation POST was attempted but its acceptance cannot be established."""


def update_service_image(cfg, org, service, image):
    """CAS the exact inspected spec with one image substitution; no CLI defaults."""
    if org not in TARGETS or service["Spec"].get("Name") != org + "_core":
        raise RuntimeError("Image update requires the scoped public service")
    # CLI reads and API writes must address the same local manager, including overrides.
    endpoint = command(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], timeout=15).strip()
    if endpoint != "unix:///var/run/docker.sock" or os.environ.get("DOCKER_HOST", endpoint) != endpoint:
        raise RuntimeError("Image update requires the fleet's local Docker socket")
    version = service["Version"]["Index"]
    if type(version) is not int or version <= 0:
        raise RuntimeError("A current Docker service version is required")
    api = docker_api("GET", "/version").get("ApiVersion", "")
    if not re.fullmatch(r"1\.[0-9]+", api) or int(api.split(".")[1]) < 30:
        raise RuntimeError("Unsupported Docker Engine service API")
    spec = copy.deepcopy(service["Spec"])
    spec["TaskTemplate"]["ContainerSpec"]["Image"] = image
    try:
        docker_api("POST", f"/v{api}/services/{org}_core/update?version={version}", body=spec,
                   registry={"username": cfg.ghcr_user, "password": cfg.ghcr_token,
                             "serveraddress": "ghcr.io"})
    except DockerAPIError as exc:
        if 400 <= exc.status < 500:
            raise  # definitive rejection; this attempt owns no deployment
        raise DockerUpdateUncertain("Service POST response was uncertain") from exc
    except Exception as exc:
        raise DockerUpdateUncertain("Service POST response was uncertain") from exc


def restore_public_image(cfg, org, candidate, expected, before_version, check_fence):
    """Advance the CAS barrier even if an uncertain POST still shows the old image."""
    deadline = time.monotonic() + 300
    for _ in range(4):
        if time.monotonic() >= deadline:
            break
        check_fence()
        current = json.loads(command(["docker", "service", "inspect", org + "_core"], timeout=15))[0]
        current_image = current["Spec"]["TaskTemplate"]["ContainerSpec"]["Image"]
        if current_image not in {candidate, expected}:
            raise RuntimeError("Service image changed concurrently; rollback refused")
        if current_image == expected and current["Version"]["Index"] > before_version:
            verify_tasks(org + "_core", expected, restored=True)
            check_fence()
            print(f"Restored previous image for {org}; prior update CAS is fenced", flush=True)
            return
        try:
            # A same-spec update advances Version.Index without restarting an unchanged
            # task. Either this CAS or the delayed original POST wins, never both.
            update_service_image(cfg, org, current, expected)
        except (RuntimeError, OSError, http.client.HTTPException) as exc:
            log.info("Reconciling uncertain image recovery: %s", type(exc).__name__)
        time.sleep(2)
    raise RuntimeError("Previous image recovery was not verified; operator inspection required")


def public_json(org, path):
    req = urllib.request.Request(f"https://{org}.hl.olatech.ai/{path}", headers={"User-Agent": "curl/8.0"})
    with urllib.request.urlopen(req, timeout=10) as response:
        return json.load(response)


def public_state(cfg, org, fields):
    if org not in TARGETS:
        raise RuntimeError("Only the two public demos may be inspected")
    service = json.loads(command(["docker", "service", "inspect", org + "_core"]))[0]
    spec = service["Spec"]
    env = dict(row.split("=", 1) for row in spec["TaskTemplate"]["ContainerSpec"]["Env"])
    required = {"HL_ORG": org, "HL_TENANT_ID": org, "HL_PG_USER": org,
                "HL_PG_DBNAME": "hl_" + org, "HL_PHONE_ACCESS_MODE": "public",
                "HL_PHONE_LIVE_MAX_SECONDS": "600"}
    if any(env.get(key) != value for key, value in required.items()):
        raise RuntimeError("Public service identity or duration policy mismatch")
    if spec["Mode"].get("Replicated", {}).get("Replicas") != 1:
        raise RuntimeError("Expected one public core replica")
    query = ("SELECT count(*) FROM public_phone_calls WHERE "
             "(state='admitted' AND expires>now()) OR "
             "(state='streaming' AND started+interval '600 seconds'>now());")
    active = command(["psql", "-h", cfg.pg_host, "-p", cfg.pg_port, "-U", org,
                      "-d", "hl_" + org, "-At", "-v", "ON_ERROR_STOP=1", "-c", query],
                     env={**os.environ, "PGPASSWORD": fields["pg_password"],
                          "PGCONNECT_TIMEOUT": "10"}).strip()
    if not active.isdigit():
        raise RuntimeError("Could not establish active public call count")
    return service, env, int(active)


def spec_differences(before, after, path=""):
    """Report changed field paths, never environment/secret values."""
    if before == after:
        return []
    if isinstance(before, dict) and isinstance(after, dict):
        return [item for key in sorted(before.keys() | after.keys())
                for item in spec_differences(before.get(key), after.get(key),
                                             (path + "." + key).strip("."))]
    item = {"path": path, "kind": "changed"}
    if isinstance(before, list) and isinstance(after, list):
        if sorted(json.dumps(x, sort_keys=True) for x in before) == sorted(json.dumps(x, sort_keys=True) for x in after):
            item["kind"] = "order_only"
    if path == "TaskTemplate.Placement.Platforms":
        for label, values in (("before", before), ("after", after)):
            item[label] = [{k: row.get(k) for k in ("Architecture", "OS")} for row in (values or [])]
    return [item]


def inspect_public(cfg, org, fields):
    service, _env, active = public_state(cfg, org, fields)
    image = service["Spec"]["TaskTemplate"]["ContainerSpec"]["Image"]
    verify_tasks(org + "_core", image)
    print(json.dumps({"org": org, "image": image, "active_calls": active,
                      "version": public_json(org, "version"),
                      "ready": public_json(org, "readyz"),
                      "previous_spec_changes": spec_differences(service.get("PreviousSpec", {}), service["Spec"]),
                      "service_versions": service_versions()}, sort_keys=True), flush=True)


def probe_public(cfg, root, org, image, build_sha, fields):
    service, _env, _active = public_state(cfg, org, fields)
    if service["Spec"]["TaskTemplate"]["ContainerSpec"]["Image"] != image or public_json(org, "version").get("build") != build_sha:
        raise RuntimeError("Probe requires the exact deployed candidate")
    tids = command(["docker", "service", "ps", "--no-trunc", "--filter", "desired-state=running", "-q", org + "_core"]).split()
    if len(tids) != 1 or not cfg.node_ssh_key_path:
        raise RuntimeError("Exactly one running public task and a diagnostics key are required")
    task = json.loads(command(["docker", "inspect", "--type", "task", tids[0]]))[0]
    if task["Status"]["State"] != "running" or task["Spec"]["ContainerSpec"]["Image"] != image:
        raise RuntimeError("Public task image mismatch")
    cid = task["Status"]["ContainerStatus"]["ContainerID"]
    if not re.fullmatch(r"[a-f0-9]{64}", cid):
        raise RuntimeError("Invalid container identity")
    node = json.loads(command(["docker", "node", "inspect", task["NodeID"]]))[0]
    entry = task["Spec"]["ContainerSpec"].get("Command", [])
    if not entry or not any("hl-entry" in part for part in entry):
        raise RuntimeError("The canonical secret entry shim is required")
    remote = shlex.join(["docker", "exec", "-i", cid, *entry, "python", "-"])
    result = subprocess.run(["ssh", "-i", str(cfg.node_ssh_key_path), "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=15", "-o", "StrictHostKeyChecking=accept-new",
        "-o", "UserKnownHostsFile=" + str(cfg.node_known_hosts_path),
        f"{cfg.node_ssh_user}@{node['Status']['Addr']}", remote],
        input=(root / ".github/scripts/probe-public-phone.py").read_text(), timeout=600,
        capture_output=True, text=True, check=False)
    summary = json.loads(result.stdout.strip().splitlines()[-1])
    print(json.dumps(summary, sort_keys=True), flush=True)
    if result.returncode:
        raise RuntimeError("Public phone probe did not complete; inspect the returned trace IDs")
    if summary.get("org") != org or summary.get("synthetic_admissions") != 11:
        raise RuntimeError("Public probe result mismatch")



@contextmanager
def admission_fence(cfg, org, fields):
    """Keep public admissions out until the no-active-call image replacement finishes."""
    proc = subprocess.Popen(
        ["psql", "-XqAt", "-h", cfg.pg_host, "-p", cfg.pg_port, "-U", org,
         "-d", "hl_" + org, "-v", "ON_ERROR_STOP=1"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env={**os.environ, "PGPASSWORD": fields["pg_password"], "PGCONNECT_TIMEOUT": "10"})
    try:
        proc.stdin.write("BEGIN;\nSET LOCAL lock_timeout='10s';\n"
                         "SET LOCAL statement_timeout='20s';\n"
                         "SET LOCAL idle_in_transaction_session_timeout='30min';\n"
                         "LOCK TABLE public_phone_calls IN SHARE MODE;\n"
                         "SELECT count(*) FROM public_phone_calls WHERE "
                         "(state='admitted' AND expires>now()) OR "
                         "(state='streaming' AND started+interval '600 seconds'>now());\n")
        proc.stdin.flush()
        count = proc.stdout.readline().strip()
        if count != "0" or proc.poll() is not None:
            raise RuntimeError("Public admission fence failed or calls are active")
        def check():
            try:
                proc.stdin.write("SELECT CASE WHEN EXISTS(SELECT 1 FROM pg_locks WHERE "
                                 "pid=pg_backend_pid() AND relation='public_phone_calls'::regclass "
                                 "AND mode='ShareLock' AND granted) THEN 'fenced' ELSE 'unfenced' END;\n")
                proc.stdin.flush()
                if proc.stdout.readline().strip() != "fenced" or proc.poll() is not None:
                    raise RuntimeError("Public admission fence was lost; further image changes refused")
            except (BrokenPipeError, OSError) as exc:
                raise RuntimeError("Public admission fence was lost; further image changes refused") from exc
        check()
        yield check
    finally:
        if proc.poll() is None:
            try:
                proc.communicate("ROLLBACK;\n", timeout=10)
            except (subprocess.TimeoutExpired, BrokenPipeError):
                proc.kill()
                proc.communicate()
        else:
            proc.communicate()


def upgrade_public(cfg, org, image, build_sha, expected, fields):
    """Change only the core image; the existing schema and service spec must fit."""
    if os.environ.get("HL_FLEET_LOCK_HELD") != "1":
        raise RuntimeError("The canonical fleet operation lock is required")
    if org not in TARGETS or not re.fullmatch(IMAGE_RE, image):
        raise RuntimeError("Invalid scoped upgrade target")
    if not re.fullmatch(r"ghcr\.io/seekmi-technologies/hidden-layer(?::[A-Za-z0-9_.-]+)?@sha256:[a-f0-9]{64}", expected):
        raise RuntimeError("An immutable expected current image is required")
    before = service_versions()
    service, env, active = public_state(cfg, org, fields)
    original = service["Spec"]
    if original["TaskTemplate"]["ContainerSpec"]["Image"] != expected or active:
        raise RuntimeError("Current image changed or public calls are active")
    actual = command(["docker", "run", "--rm", "--entrypoint", "python", image,
                      "-c", "import os; print(os.environ['HL_BUILD_SHA'])"], timeout=90).strip()
    if actual != build_sha:
        raise RuntimeError("Candidate build does not match reviewed main")
    pg_args = [arg for key in ("HL_PG_HOST", "HL_PG_PORT", "HL_PG_USER", "HL_PG_DBNAME")
               for arg in ("-e", key + "=" + env[key])]
    plan = command(["docker", "run", "--rm", "--network", "hl-data", *pg_args,
                    "-e", "HL_PG_PASSWORD", image, "db-plan"],
                   env={**os.environ, "HL_PG_PASSWORD": fields["pg_password"]}, timeout=120)
    if not re.search(r"^pending=0 downtime=0 head=[a-f0-9]+\s*$", plan, re.MULTILINE):
        raise RuntimeError("This image-only upgrade refuses pending migrations")
    print(f"Upgrade preflight {org}: no active calls, no migration; rollback={expected}", flush=True)
    with admission_fence(cfg, org, fields) as check_fence:
        update_accepted = False
        try:
            check_fence()
            update_service_image(cfg, org, service, image)
            update_accepted = True
            verify_tasks(org + "_core", image)
            deadline, ready = time.monotonic() + 180, False
            while time.monotonic() < deadline:
                check_fence()
                try:
                    if public_json(org, "version").get("build") == build_sha and public_json(org, "readyz").get("status") == "ready":
                        ready = True
                        break
                except (urllib.error.URLError, TimeoutError) as exc:
                    log.info("Waiting for public readiness: %s", type(exc).__name__)
                time.sleep(5)
            if not ready:
                raise RuntimeError("Public readiness/build verification failed")
            after = json.loads(command(["docker", "service", "inspect", org + "_core"], timeout=15))[0]["Spec"]
            after["TaskTemplate"]["ContainerSpec"]["Image"] = expected
            if after != original:
                print(json.dumps({"service_spec_changes": spec_differences(original, after)}, sort_keys=True), flush=True)
                raise RuntimeError("A service property other than its image changed")
            check_fence()
            print(f"Verified image-only upgrade {org}: build={build_sha} max_seconds=600", flush=True)
        except Exception as exc:
            check_fence()  # never restart over a caller admitted after a lost fence
            if not update_accepted and not isinstance(exc, DockerUpdateUncertain):
                # Pre-POST failures and definitive rejections own no deployment.
                raise
            restore_public_image(cfg, org, image, expected, service["Version"]["Index"], check_fence)
            raise
        finally:
            preserve_others(before, {org + "_core"})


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
    p.add_argument("mode", choices=("prepare", "preflight", "provision", "router", "verify", "inspect", "upgrade", "probe"))
    p.add_argument("org", choices=sorted(TARGETS))
    p.add_argument("image")
    p.add_argument("build_sha")
    p.add_argument("--expected-image", default="")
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
    if args.mode == "inspect":
        inspect_public(cfg, args.org, fields)
        return
    if args.mode == "probe":
        probe_public(cfg, root, args.org, args.image, args.build_sha, fields)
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
    if args.mode == "upgrade":
        preflight(cfg, root)
        if shutil.disk_usage(root).free < 3 * 1024 ** 3:
            raise SystemExit("At least 3 GiB free on the manager is required")
        with tempfile.TemporaryDirectory(prefix="registry-", dir=root) as registry_home:
            previous_config = os.environ.get("DOCKER_CONFIG")
            os.environ["DOCKER_CONFIG"] = registry_home
            try:
                asyncio.run(images.verify_pullable(cfg, args.image))
                upgrade_public(cfg, args.org, args.image, args.build_sha, args.expected_image, fields)
            finally:
                if previous_config is None:
                    os.environ.pop("DOCKER_CONFIG", None)
                else:
                    os.environ["DOCKER_CONFIG"] = previous_config
        return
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
