#!/usr/bin/env python3
"""Render an org's Docker Swarm stack from base.toml + orgs/<org>/config.toml.

Authoritative generator (the reference `docker-stack.tmpl.yml` documents the shape;
this script is what actually deploys). Emits a compose spec as JSON on stdout — JSON is
valid YAML, so `docker stack deploy -c -` accepts it directly. No third-party deps:
stdlib `tomllib` (3.11+) + `json`.

Split of responsibilities (see README):
  - NON-SECRET config  → rendered into each service's `environment:` from the merged TOML.
  - SECRET values      → docker secrets, mounted as files, exported to HL_* env by the
                          entrypoint shim (bin/hl-entry.sh). Never printed here.

Usage:  render.py <org> <image_tag>   # e.g. render.py acme ghcr.io/…/hidden-layer:acme-<sha>
"""
from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Per-org SECRET docker-secret → in-container target file (the shim maps file → HL_* env).
# `source` is the swarm secret name (`<org>_<key>`); `target` is the stable file name.
ORG_SECRETS = {
    "feishu_app_secret": "feishu_app_secret",
    "feishu_encrypt_key": "feishu_encrypt_key",
    "feishu_verification_token": "feishu_verification_token",
    "jwt_secret": "jwt_secret",
    "pg_password": "pg_password",
    "admin_password": "admin_password",
}
# SHARED secrets (one value fleet-wide) — same target name, source is the shared secret.
SHARED_SECRETS = {
    "deepseek_api_key": "deepseek_api_key",
    "composio_api_key": "composio_api_key",
    "composio_webhook_secret": "composio_webhook_secret",
    "langfuse_public_key": "langfuse_public_key",
    "langfuse_secret_key": "langfuse_secret_key",
}


def _load_toml(path: Path) -> dict:
    if not path.exists():
        return {}
    with path.open("rb") as fh:
        return tomllib.load(fh)


def _merge_env(org: str, domain: str) -> dict[str, str]:
    """base.toml (shared) overlaid with orgs/<org>/config.toml (unique). Every key becomes
    an HL_* env var. A few are computed so the operator never hand-writes them."""
    base = _load_toml(ROOT / "base.toml").get("env", {})
    org_cfg = _load_toml(ROOT / "orgs" / org / "config.toml").get("env", {})
    env = {**base, **org_cfg}
    # Computed, non-overridable — the per-org identity + wiring the substrate owns.
    env["HL_TENANT_ID"] = org
    env["HL_PG_DBNAME"] = f"hl_{org}"
    env.setdefault("HL_PUBLIC_URL", f"https://{org}.hl.{domain}")
    env["HL_HTTP_HOST"] = "0.0.0.0"
    env["HL_HTTP_PORT"] = "8080"
    env["HL_PG_HOST"] = env.get("HL_PG_HOST", "pgvector")  # shared PG service/host
    env["HL_PG_PORT"] = env.get("HL_PG_PORT", "5432")
    env["HL_AUTH_ENABLED"] = "true"
    return {k: str(v) for k, v in env.items()}


def _secret_defs(org: str) -> tuple[dict, list]:
    """The stack-level `secrets:` map (external, created by provision/deploy) + the per-service
    mount list (source=<org>_<key> or shared, target=stable file the shim reads)."""
    defs: dict = {}
    mounts: list = []
    for key, target in ORG_SECRETS.items():
        name = f"{org}_{key}"
        defs[name] = {"external": True}
        mounts.append({"source": name, "target": target})
    for key, target in SHARED_SECRETS.items():
        defs[key] = {"external": True}  # shared secrets keep their bare name
        mounts.append({"source": key, "target": target})
    return defs, mounts


def _service(command: list[str], env: dict, mounts: list, limit_mb: int, *, labels=None) -> dict:
    svc = {
        "image": IMAGE_TAG,
        # The shim exports /run/secrets/* → HL_* then `exec "$@"` (the argv below, incl `hl`).
        "entrypoint": ["/usr/local/bin/hl-entry.sh"],
        "command": command,
        "environment": env,
        "secrets": mounts,
        "configs": [{"source": f"{ORG}_hl_entry", "target": "/usr/local/bin/hl-entry.sh", "mode": 0o555}],
        "networks": ["backend", "traefik"],
        "deploy": {
            "replicas": 1,
            "restart_policy": {"condition": "any"},
            "resources": {"limits": {"memory": f"{limit_mb}M"}},
        },
    }
    if labels:
        svc["deploy"]["labels"] = labels
    return svc


def main() -> None:
    global ORG, IMAGE_TAG
    ORG, IMAGE_TAG = sys.argv[1], sys.argv[2]
    domain = _load_toml(ROOT / "base.toml").get("fleet", {}).get("domain", "<DOMAIN>")

    env = _merge_env(ORG, domain)
    secret_defs, mounts = _secret_defs(ORG)
    host = f"{ORG}.hl.{domain}"

    # Traefik routes by label on the core service only (:8080 console). Feishu is an
    # OUTBOUND websocket, so watcher/notion need no ingress.
    core_labels = {
        "traefik.enable": "true",
        f"traefik.http.routers.{ORG}.rule": f"Host(`{host}`)",
        f"traefik.http.routers.{ORG}.entrypoints": "websecure",
        f"traefik.http.routers.{ORG}.tls": "true",
        f"traefik.http.services.{ORG}.loadbalancer.server.port": "8080",
    }

    stack = {
        "services": {
            "core": _service(["hl", "run"], env, mounts, 700, labels=core_labels),
            "watcher": _service(["hl", "watch"], env, mounts, 300),
            # Notion reconcile is a daily loop (matches docker-compose's cron); one-shot +
            # restart would hammer, so keep the sleep loop inside the container.
            "notion": _service(
                ["sh", "-c", "while true; do hl ingest-notion --reconcile; sleep 86400; done"],
                env, mounts, 300,
            ),
        },
        "networks": {
            "backend": {"driver": "overlay"},
            "traefik": {"external": True, "name": "traefik-public"},
        },
        "secrets": secret_defs,
        "configs": {
            f"{ORG}_hl_entry": {"file": str(ROOT / "bin" / "hl-entry.sh")},
        },
    }
    json.dump(stack, sys.stdout, indent=2)


if __name__ == "__main__":
    main()
