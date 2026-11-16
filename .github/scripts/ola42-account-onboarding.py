"""Install a core and a new console only on the existing OLA-42 Slack sandbox."""

from __future__ import annotations

import json
import os
import subprocess
import urllib.request

CORE = "ola42test_core"
WEBUI = "ola42test_webui"
HOST = "ola42test.stevin.app"
ROUTER = "traefik.http.routers.ola42test"
REVISION = "2c61f102505b"
ONBOARDING = "HL_SLACK_ACCOUNT_ONBOARDING_ENABLED=true"
CHANNELS = 'HL_SLACK_ACCOUNT_ONBOARDING_CHANNELS=["C0CFAGRGV9U"]'
CORE_RULE = (
    f"Host(`{HOST}`) && (PathPrefix(`/api/`) || PathPrefix(`/auth/`) || "
    "PathPrefix(`/webhook/`) || PathPrefix(`/static/`) || PathPrefix(`/docs`) || "
    "Path(`/openapi.json`) || Path(`/healthz`) || Path(`/readyz`) || Path(`/version`) || "
    "Path(`/mcps/oauth/callback`) || PathRegexp(`^/mcps/[^/]+/authorize$`) || "
    "Path(`/live/manifest.webmanifest`))"
)


def bot_grants(token):
    request = urllib.request.Request(
        "https://slack.com/api/auth.test", data=b"",
        headers={"Authorization": "Bearer " + token},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        return set(response.headers.get("x-oauth-scopes", "").replace(" ", "").split(","))


def inspect_rollout(ops, cfg, env, owner, core, edge, *, image=None, build=None):
    current = ops.core_container()["Image"]
    allowed = {ops.SLACK_RECAP_IMAGE: ops.SLACK_RECAP_BUILD}
    if image is not None:
        allowed[image] = build
    if current not in allowed:
        raise RuntimeError("Unexpected ola42test core image")
    container = ops.core_container()
    ops.verify_slack_core_config(container, owner, email_link=True)
    if ops.SLACK_RECAP_CHANNELS not in container["Env"]:
        raise RuntimeError("The installed recap allowlist differs from the approved baseline")
    if ops.slack_identity(core["slack_bot_token"]) != owner["bot_user_id"]:
        raise RuntimeError("Stevinhq Bot identity differs from the approved baseline")
    grants = bot_grants(core["slack_bot_token"])
    print(json.dumps({"org": "ola42test", "email_read": "users:read.email" in grants,
                      "new_dm": "im:write" in grants}), flush=True)
    if "users:read.email" not in grants:
        raise RuntimeError("The mounted Ola SSO Test token is missing its pilot email grant")
    ops.verify(cfg, owner, image=current, build=allowed[current], edge_image=ops.SLACK_CARDS_EDGE_IMAGE)
    ops.guard_edge(cfg, owner, edge_image=ops.SLACK_CARDS_EDGE_IMAGE)
    if ops.test_route_status(cfg, owner) != "active":
        raise RuntimeError("The existing signed Stevinhq route is inactive")
    ops.signed_probe(edge["signing_secret"], read_logs=lambda since: ops.command(
        ops.edge_log_command(cfg, owner, since), timeout=15,
    ))
    revision = ops.core_query(cfg, core, env, "SELECT version_num FROM alembic_version;")
    if revision not in {ops.SLACK_ADMIN_REVISION, REVISION}:
        raise RuntimeError("Unexpected scope or schema for ola42test")
    print(f"Verified existing signed route and schema {revision}", flush=True)
    return current, revision


def migrate(ops, env, core, image, revision):
    container = ops.core_container()
    values = dict(item.split("=", 1) for item in container["Env"])
    keys = ("HL_PG_HOST", "HL_PG_PORT", "HL_PG_USER", "HL_PG_DBNAME", "HL_PG_SSLMODE")
    if values["HL_PG_DBNAME"] != "hl_ola42test" or values["HL_PG_USER"] != "ola42test":
        raise RuntimeError("Unexpected database credentials scope")
    creds = {key: values[key] for key in keys if key in values}
    pg_env = {**env, **creds, "HL_PG_PASSWORD": core["pg_password"]}
    args = ["docker", "run", "--rm", "--network", "hl-data"]
    for key in (*creds, "HL_PG_PASSWORD"):
        args.extend(("-e", key))
    plan = ops.command([*args, image, "db-plan"], env=pg_env).strip()
    expected = 0 if revision == REVISION else 1
    if f"pending={expected} downtime=0 head={REVISION}" not in plan:
        raise RuntimeError("The candidate is not the expected additive migration")
    if not expected:
        return
    backup = ["bash", str(ops.ROOT / "bin/db-backup.sh"), "ola42test", image]
    subprocess.run(backup, check=True, env={**pg_env, "BACKUP_KEEP": "1000"}, timeout=180)
    ops.command([*args, image, "db-upgrade"], env=pg_env, timeout=120)
    print("Additive Slack onboarding migration applied", flush=True)


def create_webui(ops, webui):
    labels = {
        "traefik.enable": "true",
        "traefik.swarm.network": "traefik-public",
        "traefik.http.routers.ola42test-webui.rule": f"Host(`{HOST}`)",
        "traefik.http.routers.ola42test-webui.entrypoints": "websecure",
        "traefik.http.routers.ola42test-webui.tls": "true",
        "traefik.http.routers.ola42test-webui.priority": "1",
        "traefik.http.services.ola42test-webui.loadbalancer.server.port": "8080",
    }
    ops.command(["docker", "service", "create", "--detach=false", "--with-registry-auth",
                 "--name", WEBUI, "--network", "traefik-public", "--constraint", "node.role==worker",
                 "--reserve-memory", "32M", "--limit-memory", "256M",
                 *[f"--label={key}={value}" for key, value in labels.items()], webui], timeout=400)


def upgrade(ops, cfg, env, owner, core, edge, image, build, webui):
    current, revision = inspect_rollout(ops, cfg, env, owner, core, edge, image=image, build=build)
    binding = ops.owner_binding(cfg, core, env)
    ops.preflight(cfg, owner["node"])
    ops.command(["docker", "pull", image], timeout=420)
    actual = ops.command(["docker", "run", "--rm", "--network", "none", "--entrypoint", "python", image,
                          "-c", "import os;print(os.environ['HL_BUILD_SHA'])"]).strip()
    if actual != build:
        raise RuntimeError("Candidate core digest does not match its CI build")
    migrate(ops, env, core, image, revision)
    services = ops.helpers.service_versions()
    original_labels = ops.inspect("service", [CORE])[0]["Spec"]["Labels"]
    if original_labels.get(ROUTER + ".rule") not in {f"Host(`{HOST}`)", CORE_RULE}:
        raise RuntimeError("Refusing to replace an unexpected ola42test route")
    created = WEBUI not in services
    enabling = False
    try:
        if created:
            create_webui(ops, webui)
        ops.helpers.verify_tasks(WEBUI, webui)
        if current != image:
            ops.command(["docker", "service", "update", "--detach=false", "--with-registry-auth",
                         "--image", image,
                         "--label-add", ROUTER + ".rule=" + CORE_RULE,
                         "--label-add", ROUTER + ".priority=10000", CORE], timeout=600)
        ops.helpers.verify_tasks(CORE, image)
        inspect_rollout(ops, cfg, env, owner, core, edge, image=image, build=build)
        if ops.owner_binding(cfg, core, env) != binding:
            raise RuntimeError("The existing owner Slack binding changed")
        for path in ("__webui/health", "api/login-options"):
            request = urllib.request.Request(f"https://{HOST}/{path}", headers={"User-Agent": "curl/8.0"})
            with urllib.request.urlopen(request, timeout=12) as response:
                if response.status != 200:
                    raise RuntimeError("New console health check failed")
        enabling = True
        if not {ONBOARDING, CHANNELS} <= set(ops.core_container()["Env"]):
            ops.command(["docker", "service", "update", "--detach=false", "--env-add", ONBOARDING,
                         "--env-add", CHANNELS, CORE], timeout=600)
        ops.helpers.verify_tasks(CORE, image)
        if not {ONBOARDING, CHANNELS} <= set(ops.core_container()["Env"]):
            raise RuntimeError("Onboarding flag or channel allowlist did not converge")
        inspect_rollout(ops, cfg, env, owner, core, edge, image=image, build=build)
    except Exception:
        if enabling:
            # Keep the new mailbox-proof guards and schema in service after intake starts.
            ops.command(["docker", "service", "update", "--detach=false",
                         "--env-rm", ONBOARDING.split("=")[0], "--env-rm", CHANNELS.split("=")[0],
                         CORE], timeout=410)
        elif current != image and ops.core_container()["Image"] == image:
            ops.command(["docker", "service", "rollback", "--detach=false", CORE], timeout=410)
        if not enabling and created and WEBUI in ops.helpers.service_versions():
            ops.command(["docker", "service", "rm", WEBUI])
        raise
    print("Verified the new core, console, signed ingress and existing binding", flush=True)
