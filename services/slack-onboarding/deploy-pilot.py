"""Deploy the reviewed Olatech pilot from an isolated fleetbot checkout."""

import hashlib
import hmac
import importlib.util
import json
import os
import re
import secrets
import shlex
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from importlib.machinery import SourceFileLoader

ROOT = Path(__file__).resolve().parents[2]
ORG = "slackonboardtest"
TEAM = "T0C14QNCM43"
APP = "A0CJBUL0N9J"
CLIENT = "12038838429139.12623972022324"
STACK = "slackonboardedge"
ORG_URL = f"https://{ORG}.stevin.app"
EDGE_URL = f"https://{STACK}.stevin.app"
WORKER = "vmi3531928"
CORE_BUILD = "c3763ed556ca471d8b78e7c80b920ac017c1742d"
CORE_IMAGE = "ghcr.io/seekmi-technologies/hidden-layer@sha256:0281e4de78e889eefa3b521e3a5b554eefe76e6d2d90b7808c14599c5dccc1d4"
WEBUI_IMAGE = "ghcr.io/seekmi-technologies/stevin-webui@sha256:556c336419207e1dae9755bc5efcdc38d74b2e4b7158aeb0863a6eeebda0763b"
EDGE_IMAGE = "ghcr.io/seekmi-technologies/hl-edge@sha256:d7e1d61e37cf9aa7428bafd4eeafb45604876455c5b445f0feb3946a2688fbfd"
PG_IMAGE = "postgres@sha256:e0e53cfa0884f3cc216a621033e4f38dceb49e52218ac77facc8e48f02973093"
CORE_BEFORE = "ghcr.io/seekmi-technologies/hidden-layer:test-ola42-slack-s3-cards-a4afcd8@sha256:bc8e903e1d24169efbfd903943bdda87ef8ebdc0c5289c4b592bb7fded6ab7ad"
ALLOWED_SERVICES = {ORG + "_core", ORG + "_webui", STACK + "_edge", STACK + "_route-db"}
MOUNTS = Path("/run/secrets")
SERVICE_DIR = Path(__file__).resolve().parent


def load_module(name, path):
    spec = importlib.util.spec_from_loader(name, SourceFileLoader(name, str(path)))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ops = load_module("pilot_ops", ROOT / ".github/scripts/public-phone-operator.py")
command = ops.command
core_config = load_module("core_config", SERVICE_DIR / "core-config.py")


def inspect(kind, name):
    return json.loads(command(["docker", kind, "inspect", name]))[0]


def config_secret(name):
    value = (MOUNTS / name).read_text().strip()
    if not value:
        raise RuntimeError(f"Empty provisioned fleet mount: {name}")
    return value


def authenticate(directory):
    os.environ["SOPS_AGE_KEY"] = config_secret("fleetbot_age_key")
    os.environ["DOCKER_CONFIG"] = directory
    command(["docker", "login", "ghcr.io", "-u", os.environ.get("FLEETBOT_GHCR_USER", "seekmi-fleet-bot"),
             "--password-stdin"], input=config_secret("fleetbot_ghcr_token"))


def staged_values():
    fields = json.loads(command(["sops", "--decrypt", "--input-type", "json", "--output-type", "json",
                                 str(ROOT / "pilot-credentials.enc")]))
    if (fields.get("org"), fields.get("team"), fields.get("app"), fields.get("slack_client_id")) != (
            ORG, TEAM, APP, CLIENT):
        raise RuntimeError("Encrypted credentials do not identify the reviewed Olatech pilot")
    for key, pattern in {
        "slack_client_secret": r"[0-9a-f]{32}", "signing_secret": r"[0-9a-f]{32}",
        "slack_edge_key": r"[0-9a-f]{64}", "route_db_password": r"[0-9a-f]{64}",
        "resource_secret_key": r"[0-9a-zA-Z_-]{43}=",
    }.items():
        if not re.fullmatch(pattern, fields.get(key, "")):
            raise RuntimeError(f"Encrypted pilot field has an unexpected format: {key}")
    return fields


def materialize(fields):
    existing = set(command(["docker", "secret", "ls", "--format", "{{.Name}}"]).splitlines())
    for name, field in {
        f"{ORG}_slack_client_id": "slack_client_id",
        f"{ORG}_slack_client_secret": "slack_client_secret",
        f"{ORG}_slack_edge_key": "slack_edge_key",
        f"{ORG}_resource_secret_key": "resource_secret_key",
        f"{STACK}_signing_secret": "signing_secret",
        f"{STACK}_route_db_password": "route_db_password",
    }.items():
        value = fields[field]
        labels = {"stevin.slack-app": APP, "stevin.value-sha256": hashlib.sha256(value.encode()).hexdigest()}
        if name in existing:
            found = inspect("secret", name)["Spec"].get("Labels") or {}
            if any(found.get(key) != expected for key, expected in labels.items()):
                raise RuntimeError(f"Existing secret has a different owner or value: {name}")
        else:
            command(["docker", "secret", "create", *[f"--label={k}={v}" for k, v in labels.items()],
                     name, "-"], input=value)


def assert_target(services):
    for name in services:
        if name.startswith((ORG + "_", STACK + "_")) and name not in ALLOWED_SERVICES:
            raise RuntimeError(f"Refusing unexpected service in the pilot stacks: {name}")
    candidates = {
        ORG + "_core": {CORE_BEFORE, CORE_IMAGE},
        ORG + "_webui": {WEBUI_IMAGE},
        STACK + "_edge": {EDGE_IMAGE},
        STACK + "_route-db": {PG_IMAGE},
    }
    if ORG + "_core" not in services:
        raise RuntimeError("The existing pilot core was not found")
    for name in ALLOWED_SERVICES & services.keys():
        spec = inspect("service", name)["Spec"]
        if spec["TaskTemplate"]["ContainerSpec"]["Image"] not in candidates[name]:
            raise RuntimeError(f"Unexpected existing image for {name}")
        if name.startswith(STACK + "_") and spec.get("Labels", {}).get("stevin.slack-app") != APP:
            raise RuntimeError(f"Unexpected Slack app ownership for {name}")
    worker = inspect("node", WORKER)
    if (worker["Spec"]["Role"], worker["Spec"]["Availability"], worker["Status"]["State"]) != (
            "worker", "active", "ready"):
        raise RuntimeError("The pilot worker is not active and ready")
    return worker["Status"]["Addr"]


def deploy_core():
    config = ROOT / "orgs" / ORG / "config.toml"
    config.write_text(core_config.render(config.read_text(), APP, WEBUI_IMAGE))
    subprocess.run(["bash", str(ROOT / "bin/deploy.sh"), ORG, CORE_IMAGE,
                    "--use-existing-prerequisites"], check=True, cwd=ROOT, timeout=780)
    ops.verify_tasks(ORG + "_core", CORE_IMAGE)
    ops.verify_tasks(ORG + "_webui", WEBUI_IMAGE)
    receipt = json.loads(http(ORG_URL + "/version")[1])
    if receipt.get("build") != CORE_BUILD or http(ORG_URL + "/__webui/health")[0] != 200:
        raise RuntimeError("The public pilot URL is not serving the approved build and UI")


def edge_cli(address, *args):
    key = MOUNTS / "fleetbot_node_ssh_key"
    known_hosts = os.environ.get("FLEETBOT_NODE_KNOWN_HOSTS", "/opt/hl-fleet/node_known_hosts")
    user = os.environ.get("FLEETBOT_NODE_SSH_USER", "hlops")
    script = '''set -eu
ids=$(docker ps -q --filter label=com.docker.swarm.service.name=slackonboardedge_edge)
test -n "$ids"; test "$(printf '%s\\n' "$ids" | wc -l)" -eq 1
docker exec "$ids" python /edge/entry.py ''' + shlex.join(args)
    return command(["ssh", "-i", str(key), "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                    "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={known_hosts}",
                    f"{user}@{address}", script], timeout=30)


def http(url, data=None, headers=None):
    req = Request(url, data=data, headers={"User-Agent": "curl/8.0", **(headers or {})})
    try:
        with urlopen(req, timeout=12) as response:
            return response.status, response.read(50000)
    except HTTPError as exc:
        return exc.code, b""


def sign_probe(signing_secret):
    def post(payload, signed):
        raw = json.dumps(payload, separators=(",", ":")).encode()
        stamp = str(int(time.time()))
        headers = {"Content-Type": "application/json"}
        if signed:
            base = b"v0:" + stamp.encode() + b":" + raw
            digest = hmac.new(signing_secret.encode(), base, hashlib.sha256).hexdigest()
            headers.update({"X-Slack-Request-Timestamp": stamp, "X-Slack-Signature": "v0=" + digest})
        return http(EDGE_URL + "/slack/events", raw, headers)

    challenge = "stevin-pilot-" + secrets.token_hex(12)
    payload = {"type": "url_verification", "challenge": challenge}
    for _ in range(15):
        try:
            if post(payload, signed=False)[0] == 401:
                break
        except (URLError, TimeoutError):
            pass
        time.sleep(3)
    else:
        raise RuntimeError("Dedicated edge did not reject an unsigned payload")
    status, body = post(payload, signed=True)
    if status != 200 or json.loads(body).get("challenge") != challenge:
        raise RuntimeError("Dedicated edge did not accept the Olatech App signature")

    started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # No event ID or actionable fields: core rejects this before any turn can run.
    status, _ = post({"type": "event_callback", "team_id": TEAM, "api_app_id": APP, "event": {}}, signed=True)
    if status != 200:
        raise RuntimeError(f"Signed Olatech event was not accepted by the edge (HTTP {status})")
    for _ in range(6):
        logs = command(["docker", "service", "logs", "--since", started, STACK + "_edge"],
                       merge_output=True, timeout=15)
        if f"forward team={TEAM} refused by instance: 422" in logs:
            print("Verified unsigned rejection, signed challenge, and signed Olatech forwarding to the pilot core")
            return
        time.sleep(2)
    raise RuntimeError("No authenticated Olatech edge-to-core receipt was observed")


def deploy_edge(address, signing_secret):
    env = {**os.environ, "SLACK_ONBOARD_EDGE_NODE": WORKER}
    subprocess.run(["docker", "stack", "deploy", "--with-registry-auth", "--detach=false", "-c",
                    str(SERVICE_DIR / "edge-stack.yml"), STACK], check=True, env=env, timeout=360)
    ops.verify_tasks(STACK + "_route-db", PG_IMAGE)
    ops.verify_tasks(STACK + "_edge", EDGE_IMAGE)
    edge_cli(address, "db-init")
    edge_cli(address, "add-route", "--team-id", TEAM, "--instance-url", ORG_URL,
             "--key-ref", "HLEDGE_KEY_SLACKONBOARDTEST")
    sign_probe(signing_secret)


def main():
    if os.environ.get("HL_FLEET_LOCK_HELD") != "1":
        raise RuntimeError("The fleet operations lock is required")
    before = ops.service_versions()
    address = assert_target(before)
    try:
        with tempfile.TemporaryDirectory(prefix="slack-pilot-docker-") as docker_config:
            authenticate(docker_config)
            fields = staged_values()
            materialize(fields)
            deploy_core()
            deploy_edge(address, fields["signing_secret"])
    finally:
        ops.preserve_others(before, ALLOWED_SERVICES)


if __name__ == "__main__":
    main()
