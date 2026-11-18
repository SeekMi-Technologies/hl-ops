"""Switch only ola42test to the formal Stevin App, keeping a Swarm rollback."""

import base64
import hashlib
import json
import re
import shlex
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ORG = "ola42test"
TEAM = "T0CEVA9UKS4"
APP = "A0CJJ5NE8NP"
EDGE = "stevinmarketplaceedge"
CORE = ORG + "_core"
WEBUI = ORG + "_webui"
HOST = "https://ola42test.stevin.app"
CORE_IMAGE = "ghcr.io/seekmi-technologies/hidden-layer@sha256:6c446a1a4a609b2d9e12abfd37529ff1d01cf865c9db0089fed637806ed65bcb"
CORE_BUILD = "4cce20662b447cde5a071fae6909f82b47e5d335"
PREVIOUS_IMAGE = "ghcr.io/seekmi-technologies/hidden-layer@sha256:ac5f4947838e28a4e2ed224f2b7324b3db1fb9e29b67d09e024161697c8f4c57"
PREVIOUS_BUILD = "074679322335a12f77a97096a57e435a434dd076"
WEBUI_IMAGE = "ghcr.io/seekmi-technologies/stevin-webui@sha256:91310d8f2ae0f6df12a2b69754851f356a60817459dbb43efe8a854980bcc8e4"
REVISION = "2c61f102505b"
ENTRY_PATH = "/usr/local/bin/hl-entry.sh"
CORE_FIELDS = ("slack_client_id", "slack_client_secret", "slack_edge_key", "resource_secret_key")
OLD_FIELDS = CORE_FIELDS[:3] + ("slack_bot_token",)
SWITCH_SERVICES = {CORE, EDGE + "_edge", EDGE + "_route-db"}


def secret_values(ops, env):
    ciphertext = ops.ROOT / "slack-credentials.enc"
    raw = ops.command(["sops", "--decrypt", "--input-type", "json", "--output-type", "json",
                       str(ciphertext)], env=env)
    values = json.loads(raw)
    if (values.get("org"), values.get("team"), values.get("app")) != (ORG, TEAM, APP):
        raise RuntimeError("The sealed payload does not identify the approved Slack cutover")
    for name, pattern in {
        "slack_client_id": r"[0-9]+\.[0-9]+",
        "slack_client_secret": r"[0-9a-f]{32}",
        "signing_secret": r"[0-9a-f]{32}",
        "slack_edge_key": r"[0-9a-f]{64}",
        "route_db_password": r"[0-9a-f]{64}",
        "resource_secret_key": r"[0-9A-Za-z_-]{43}=",
    }.items():
        if not isinstance(values.get(name), str) or not re.fullmatch(pattern, values[name]):
            raise RuntimeError("Unexpected sealed field format: " + name)
    if values["slack_client_id"] != "12505349971888.12630192484771":
        raise RuntimeError("The Slack OAuth client does not belong to the reviewed App")
    return values


def edge_command(ops, cfg, owner, *args):
    script = f"""set -eu
ids=$(docker ps -q --filter label=com.docker.swarm.service.name={EDGE}_edge)
test -n "$ids"; test "$(printf '%s\n' "$ids" | wc -l)" -eq 1
docker exec "$ids" python /edge/entry.py """ + shlex.join(args)
    return ops.command(
        ["ssh", "-i", str(cfg.node_ssh_key_path), "-o", "BatchMode=yes",
         "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=yes",
         "-o", "UserKnownHostsFile=" + str(cfg.node_known_hosts_path),
         f"{cfg.node_ssh_user}@{owner['address']}", script],
        timeout=40,
    )


def prepare_edge(ops, cfg, owner, values, services):
    images = {EDGE + "_edge": ops.SLACK_CARDS_EDGE_IMAGE, EDGE + "_route-db": ops.PG_IMAGE}
    for name in (name for name in services if name.startswith(EDGE + "_")):
        spec = ops.inspect("service", [name])[0]["Spec"]
        if (spec.get("Labels", {}).get("ola42.owner") != APP
                or spec["TaskTemplate"]["ContainerSpec"]["Image"] != images.get(name)):
            raise RuntimeError("Unexpected ownership or image in the formal App edge namespace")
    for name, field in (
        ("signing_secret", "signing_secret"),
        ("envelope_key", "slack_edge_key"),
        ("route_db_password", "route_db_password"),
    ):
        ops.secret_create(EDGE + "_" + name, values[field])
    spec = ops.stack(ops.ROOT, owner["node"], APP, stack_name=EDGE,
                     edge_image=ops.SLACK_CARDS_EDGE_IMAGE)
    ops.command(["docker", "stack", "deploy", "--with-registry-auth", "--resolve-image", "never",
                 "--detach=false", "-c", "-", EDGE], input=json.dumps(spec), timeout=420)
    for name, image in images.items():
        ops.helpers.verify_tasks(name, image)
    ops.verify_public_route(EDGE, "healthz", "status", "ok")
    edge_command(ops, cfg, owner, "db-init")
    edge_command(ops, cfg, owner, "add-route", "--team-id", TEAM, "--instance-url", HOST,
                 "--key-ref", "HLEDGE_KEY_OLA42TEST")


def checked_entrypoint(ops, container):
    mounts = [item for item in container["Configs"] if item.get("File", {}).get("Name") == ENTRY_PATH]
    # Swarm stack deploy prefixes the rendered ola42test_hl_entry_<digest>
    # name with the stack name. The file target remains the canonical entrypoint.
    if len(mounts) != 1 or not re.fullmatch(r"(?:ola42test_){1,2}hl_entry_[0-9a-f]{8}",
                                             mounts[0]["ConfigName"]):
        names = [item.get("ConfigName") for item in mounts]
        print("Existing entrypoint config names:", names, flush=True)
        raise RuntimeError("Unexpected existing ola42test entrypoint configuration")
    old = mounts[0]["ConfigName"]
    config = ops.inspect("config", [old])[0]["Spec"]
    source = base64.b64decode(config["Data"], validate=True).decode()
    anchor = "slack_edge_key:HL_SLACK_EDGE_KEY\n"
    if source.count(anchor) != 1 or "resource_secret_key:HL_RESOURCE_SECRET_KEY" in source:
        raise RuntimeError("Unexpected credential map in the existing entrypoint")
    candidate = source.replace(anchor, anchor + "resource_secret_key:HL_RESOURCE_SECRET_KEY\n")
    name = ORG + "_marketplace_entry_" + hashlib.sha256(candidate.encode()).hexdigest()[:12]
    return old, name, candidate


def replacement_args(ops, container, values):
    old_config, new_config, data = checked_entrypoint(ops, container)
    existing = ops.command(["docker", "config", "ls", "--format", "{{.Name}}"]).splitlines()
    if new_config in existing:
        actual = ops.inspect("config", [new_config])[0]["Spec"]
        if base64.b64decode(actual["Data"], validate=True).decode() != data:
            raise RuntimeError("The staged entrypoint does not match the reviewed config")
    else:
        ops.command(["docker", "config", "create", new_config, "-"], input=data)
    by_target = {item["File"]["Name"]: item["SecretName"] for item in container["Secrets"]}
    if any(by_target.get(key) not in {ORG + "_" + key, f"{ORG}_{ORG}_{key}"} for key in OLD_FIELDS):
        raise RuntimeError("Unexpected secret mapping for the old Slack connection")
    args = [
        "--config-rm", old_config,
        "--config-add", f"source={new_config},target={ENTRY_PATH},mode=0555",
        "--env-rm", "HL_SLACK_BOT_ENABLED",
        "--env-rm", "HL_SLACK_BOT_USER_ID",
        "--env-rm", "HL_SLACK_HISTORY_CHANNELS",
        "--env-add", "HL_SLACK_MANAGED_INSTALL_ENABLED=true",
        "--env-add", f"HL_SLACK_API_APP_ID={APP}",
        "--env-add", "HL_RESOURCE_SECRET_PROVIDER=deployment",
        "--env-add", 'HL_RESOURCE_SECRET_ENCRYPT_IDS=["channel:managed:slack"]',
    ]
    for key in OLD_FIELDS:
        args.extend(("--secret-rm", by_target[key]))
    for key in CORE_FIELDS:
        source = ORG + "_marketplace_" + key
        ops.secret_create(source, values[key])
        args.extend(("--secret-add", f"source={source},target={key}"))
    return args


def verify_switched(ops, cfg, env, owner, core, original_binding, values):
    ops.helpers.verify_tasks(CORE, CORE_IMAGE)
    ops.verify_public_route(ORG, "version", "build", CORE_BUILD)
    ops.verify_public_route(ORG, "readyz", "status", "ready")
    ops.helpers.verify_tasks(WEBUI, WEBUI_IMAGE)
    current_env = set(ops.core_container()["Env"])
    if not {f"HL_SLACK_API_APP_ID={APP}", "HL_SLACK_MANAGED_INSTALL_ENABLED=true"} <= current_env:
        raise RuntimeError("Formal App config did not converge")
    if ops.owner_binding(cfg, core, env) != original_binding:
        raise RuntimeError("The existing Owner identity binding changed")

    def logs(since):
        return ops.command(ops.edge_log_command(cfg, owner, since, edge_stack=EDGE),
                           merge_output=True, timeout=20)

    ops.signed_probe(values["signing_secret"], edge_stack=EDGE, app_id=APP, read_logs=logs)
    request = Request(HOST + "/auth/slack/install/callback", headers={"User-Agent": "curl/8.0"})
    try:
        with urlopen(request, timeout=12) as response:
            status = response.status
    except HTTPError as error:
        status = error.code
    if status not in {401, 403}:
        raise RuntimeError(f"Unauthenticated OAuth callback returned unexpected HTTP {status}")
    print("Verified formal App edge-to-core signature and owner-gated HTTPS install callback", flush=True)


def run(ops, cfg, env, owner, core, mode):
    values = secret_values(ops, env)
    container = ops.core_container()
    binding = ops.owner_binding(cfg, core, env)
    services = ops.helpers.service_versions()
    if container["Image"] == CORE_IMAGE:
        verify_switched(ops, cfg, env, owner, core, binding, values)
        return
    if container["Image"] != PREVIOUS_IMAGE:
        raise RuntimeError("The running ola42test core is outside the approved rollback baseline")
    ops.verify_slack_core_config(container, owner, email_link=True)
    ops.verify(cfg, owner, image=PREVIOUS_IMAGE, build=PREVIOUS_BUILD,
               edge_image=ops.SLACK_CARDS_EDGE_IMAGE)
    ops.helpers.verify_tasks(WEBUI, WEBUI_IMAGE)
    if ops.test_route_status(cfg, owner) != "active":
        raise RuntimeError("The existing Slack route is unavailable for rollback")
    schema = ops.core_query(cfg, core, env, "SELECT version_num FROM alembic_version;")
    if schema != REVISION:
        raise RuntimeError("Unexpected ola42test schema revision")
    if ops.core_query(cfg, core, env, "SELECT count(*) FROM integrations WHERE provider='slack';") != "0":
        raise RuntimeError("An existing persisted Slack installation requires a separate migration")
    ops.preflight(cfg, owner["node"])
    checked_entrypoint(ops, container)
    if mode == "marketplace-check":
        print("Verified current core, console, active rollback route, schema and staged credentials", flush=True)
        return
    ops.command(["docker", "pull", CORE_IMAGE], timeout=420)
    prepare_edge(ops, cfg, owner, values, services)
    args = replacement_args(ops, container, values)
    try:
        ops.command(["docker", "service", "update", "--detach=false", "--with-registry-auth",
                     "--update-failure-action", "rollback", "--image", CORE_IMAGE,
                     *args, CORE], timeout=600)
        verify_switched(ops, cfg, env, owner, core, binding, values)
    except Exception:
        if ops.core_container()["Image"] == CORE_IMAGE:
            ops.command(["docker", "service", "rollback", "--detach=false", CORE], timeout=420)
        ops.verify_public_route(ORG, "version", "build", PREVIOUS_BUILD)
        raise
