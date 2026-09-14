#!/usr/bin/env python3
"""Render a one-shot Swarm service for memory-history audit or migration.

The job reuses the same image, environment, Docker secrets, entrypoint config, data
network, and placement policy as the org core. It has no Traefik labels or public port,
and restart condition ``none`` makes the selected job execute exactly once.

Usage: render_memory_scope.py <org> <image_tag> <audit|dry-run|apply|rollback>
"""
from __future__ import annotations

import json
import re
import sys

import render

_ORG_RE = re.compile(r"^[a-z0-9_]+$")
_MODES = {"audit", "dry-run", "apply", "rollback"}


def build_stack(org: str, image_tag: str, mode: str) -> dict:
    """Build the isolated maintenance stack, or fail before resolving any paths."""
    if not _ORG_RE.fullmatch(org):
        raise ValueError("org must contain only lowercase letters, digits, and underscores")
    if mode not in _MODES:
        raise ValueError("mode must be audit, dry-run, apply, or rollback")

    org_cfg = render._load_toml(render.ROOT / "orgs" / org / "config.toml")
    if not org_cfg:
        raise ValueError(f"unknown org {org!r}")
    org_deploy = org_cfg.get("deploy", {})
    fleet = render._load_toml(render.ROOT / "base.toml").get("fleet", {})
    render.ORG = org
    render.IMAGE_TAG = image_tag
    render.PLACEMENT_HOSTNAME = org_deploy.get("node_hostname")
    # The module global is not reset between calls and defaults to (), so this job used to
    # render with NO label constraint at all while the docstring above promised the core's
    # placement policy — including, for sandbox, the landlock label it declares for itself.
    render.PLACEMENT_LABELS = render._node_labels(fleet, org_deploy)
    render.CORE_NODE_ROLE = org_deploy.get(
        "node_role", fleet.get("core_node_role", "worker")
    )

    domain = fleet.get("domain", "<DOMAIN>")
    env = render._merge_env(org, domain)
    # This job only talks to the org-scoped database. In particular, it must not inherit
    # provider credentials such as the Realtime API key from the long-running core.
    secret_defs, mounts = render._secret_defs(org, only_targets={"pg_password"})
    # The Typer ``hl`` entrypoint imports the long-running application surface before
    # dispatching subcommands (~342 MB RSS with the locked application dependencies).  This
    # task has a deliberately small 256 MB limit, so invoke the selected packaged
    # history module directly (~43 MB RSS for migration) instead of paying for unrelated
    # channels, model and MCP imports. Human-facing ``hl`` commands call the same modules.
    if mode == "audit":
        command = [
            "python",
            "-m",
            "hidden_layer.memory.history_audit",
            "--tenant",
            org,
        ]
    else:
        command = [
            "python",
            "-m",
            "hidden_layer.memory.scope_migration",
            "--tenant",
            org,
        ]
        if mode != "dry-run":
            command.append(f"--{mode}")
    service = render._service(command, env, mounts, 256)
    service["networks"] = ["data"]
    service["deploy"]["restart_policy"] = {"condition": "none"}

    return {
        "services": {"memory_scope": service},
        "networks": {"data": {"external": True, "name": "hl-data"}},
        "secrets": secret_defs,
        "configs": {
            f"{org}_{render.ENTRY_NAME}": {"file": "./bin/hl-entry.sh"},
        },
    }


def main() -> None:
    if len(sys.argv) != 4:
        raise SystemExit(
            "usage: render_memory_scope.py <org> <image_tag> "
            "<audit|dry-run|apply|rollback>"
        )
    try:
        stack = build_stack(sys.argv[1], sys.argv[2], sys.argv[3])
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    json.dump(stack, sys.stdout, indent=2)


if __name__ == "__main__":
    main()
