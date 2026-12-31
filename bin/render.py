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

import hashlib
import json
import os
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# docker configs are immutable — version the shim's config name by content, so a changed
# hl-entry.sh deploys as a NEW config instead of failing "only updates to Labels are allowed".
ENTRY_NAME = f"hl_entry_{hashlib.sha256((ROOT / 'bin' / 'hl-entry.sh').read_bytes()).hexdigest()[:8]}"

# deploy.sh sets HL_PRESENT_SECRETS to the comma-list of docker secrets that actually exist, so
# we only declare/attach a secret the operator provided. Optional platform keys (langfuse,
# composio_webhook) are skipped when blank (see secrets.sh) — referencing a missing external
# secret would make `docker stack deploy` fail with "secret not found". Unset (e.g. unit tests) →
# include every defined secret, preserving the original behavior.
_present_env = os.environ.get("HL_PRESENT_SECRETS")
PRESENT: set[str] | None = (
    set(filter(None, _present_env.split(","))) if _present_env is not None else None
)

# deploy.sh sets this for a release carrying a migration the OLD code cannot survive (a
# revision declaring requires_downtime; see `hl db-plan`). It turns off swarm's automatic
# rollback and forces stop-first — see _service() for why reverting is the wrong move
# there. Per-DEPLOY, not per-org: nothing to remember to set, and nothing to remember to
# revert once the release is out.
NO_ROLLBACK = bool(os.environ.get("HL_DEPLOY_NO_ROLLBACK"))


def _has(name: str) -> bool:
    return PRESENT is None or name in PRESENT

# Per-org SECRET docker-secret → in-container target file (the shim maps file → HL_* env).
# `source` is the swarm secret name (`<org>_<key>`); `target` is the stable file name.
ORG_SECRETS = {
    "feishu_app_secret": "feishu_app_secret",
    "feishu_encrypt_key": "feishu_encrypt_key",
    "feishu_verification_token": "feishu_verification_token",
    # Legacy storage slot, retained for existing secret tooling. Rendering ignores
    # this org source: all cores select the shared provider credential below.
    "realtime_api_key": "realtime_api_key",
    "participation_api_key": "participation_api_key",
    # Twilio Auth Token signs inbound-call callbacks and Verify OTP calls. An absent
    # secret leaves Settings.twilio_auth_token empty, so phone verification stays off.
    "twilio_auth_token": "twilio_auth_token",
    # The org's bearer for hl-edge POST /github/routes/* (shared GitHub App webhooks).
    # Derived per org from the shared github_edge_register_master_key by
    # bin/github-edge-token.sh, and mounted only with [deploy].github_edge = true
    # (_github_edge): a core holding it accepts ONLY edge-signed GitHub webhooks.
    "github_edge_register_token": "github_edge_register_token",
    # Signed Live SIP admission belongs to one org, never the shared fleet.
    "phone_sip_webhook_secret": "phone_sip_webhook_secret",
    "jwt_secret": "jwt_secret",
    "pg_password": "pg_password",
    "admin_password": "admin_password",
    # Per-core bearer shared with HIDE-whatsapp. Each org must use a unique token so the
    # bridge can authenticate outbound calls and cores reject cross-tenant webhooks.
    "wa_bridge_token": "wa_bridge_token",
    # Slack OIDC clients are optional and per org. A test app must never become
    # a fleet-wide login provider on an unrelated org's next deploy.
    "slack_client_id": "slack_client_id",
    "slack_client_secret": "slack_client_secret",
    # Artifact blob store credentials — PER ORG, not shared: the org's own Contabo user,
    # which its bucket's policy is the only non-admin principal allowed into, so one core's
    # keys cannot read another org's files. Created by bin/blobstore.py straight from the
    # Contabo API (never in secrets.enc); absent → no blob store, no HL_BLOB_BUCKET.
    "blob_access_key": "blob_access_key",
    "blob_secret_key": "blob_secret_key",
    # Encrypts the managed Slack bot token at rest (urlsafe-base64, 32 bytes). Its presence
    # is what turns managed Slack on for the org (_merge_env).
    "resource_secret_key": "resource_secret_key",
    # Exa API key override for the Stevin Tools card (search_web / fetch_web). When present
    # it beats the fleet-wide key below; absent → the org inherits the shared key.
    "exa_api_key": "exa_api_key",
}
# SHARED secrets (one value fleet-wide) — same target name, source is the shared secret.
SHARED_SECRETS = {
    "deepseek_api_key": "deepseek_api_key",
    "realtime_api_key": "realtime_api_key",
    "composio_api_key": "composio_api_key",
    "composio_webhook_secret": "composio_webhook_secret",
    "langfuse_public_key": "langfuse_public_key",
    "langfuse_secret_key": "langfuse_secret_key",
    "stripe_secret_key": "stripe_secret_key",
    # Absent → the app simply never mounts the transcribe_audio tool (the key IS the
    # feature flag: Settings.transcription_configured is bool(elevenlabs_api_key)).
    "elevenlabs_api_key": "elevenlabs_api_key",
    # One sending account for the fleet: sign-in codes and invitations (console email
    # login). Only read when base.toml flips HL_MAIL_BACKEND to "smtp"; with the app's
    # default "log" backend both may be absent and the mail lands in the process log.
    "smtp_username": "smtp_username",
    "smtp_password": "smtp_password",
    # Fleet default for the Google vendor (Gemini API, AI Studio key; app HL_GOOGLE_API_KEY).
    # The key IS the switch: gemini cards enter the selection surface only where it is set.
    # Absent → no Google vendor; an org can still bring its own via customer_keys["google"].
    "google_api_key": "google_api_key",
    # Shared Exa key for managed web search. Usage and revocation are fleet-wide while Exa's
    # key-management API is unavailable; an org-specific exa_api_key remains the migration path.
    "exa_api_key": "exa_api_key",
    # Sign in with Google: ONE OAuth client for the fleet (the stevin GCP project), its
    # callback brokered by hl-edge (base.toml HL_SSO_BROKER_URL). Both set = the Google
    # button on /login; absent → no button.
    "google_client_id": "google_client_id",
    "google_client_secret": "google_client_secret",
    # The Google Workspace sending account (yuandong@ + app password, From the noreply@ alias),
    # mounted onto the SAME files as the Zoho pair it replaces. New names because every running
    # core mounts smtp_username/password and swarm cannot change an in-use secret.
    # The official Stevin Slack App: one client for every org (self-serve install, Slack
    # SSO), and the bearer orgs present to hl-edge POST /routes/* (edge/stack.yml
    # hl-edge_register_token holds the same value). An org's own slack_client_* wins.
    "stevin_slack_client_id": "slack_client_id",
    "stevin_slack_client_secret": "slack_client_secret",
    "slack_edge_register_token": "slack_edge_register_token",
    "smtp_google_username": "smtp_username",
    "smtp_google_password": "smtp_password",
    # The Stevin GitHub App (core #1148): one App for the fleet. Mounted only where the org
    # opts in with [deploy].github_app = true (_github_app). A core with the App configured but
    # no encrypted resource store refuses to boot. The private key is stored as one line
    # with literal \n escapes (dotenv), and the core turns them back into newlines.
    "github_client_secret": "github_client_secret",
    "github_app_webhook_secret": "github_app_webhook_secret",
    "github_app_private_key": "github_app_private_key",
}
GITHUB_APP_SECRETS = {"github_client_secret", "github_app_webhook_secret", "github_app_private_key"}
# Shared secrets read by hl-edge only (edge/stack.yml), never mounted on a core.
EDGE_SHARED_SECRETS = {"github_edge_register_master_key"}
# Both Google SMTP secrets present → they replace the Zoho pair and base.toml [mail_google]
# overlays [env], so host, account and From switch together on each org's next deploy.
GOOGLE_SMTP = ("smtp_google_username", "smtp_google_password")


def _load_toml(path: Path) -> dict:
    if not path.exists():
        return {}
    with path.open("rb") as fh:
        return tomllib.load(fh)


def _github_app(org: str, *, require_secrets: bool = True) -> bool:
    """[deploy].github_app: mount the shared Stevin GitHub App secrets on this org's core.

    Opt-in per org, because it needs a core with #1148 AND the org's resource_secret_key.
    Such a core refuses to boot with the App configured but no encrypted resource store,
    and an older core refuses any encrypt id besides Slack's.
    """
    flag = _load_toml(ROOT / "orgs" / org / "config.toml").get("deploy", {}).get("github_app", False)
    if not isinstance(flag, bool):
        raise SystemExit(f"[deploy].github_app must be true or false, got {flag!r}")
    if flag and not _has(f"{org}_resource_secret_key"):
        raise SystemExit(f"[deploy].github_app needs the {org}_resource_secret_key secret first")
    # A core rendered without them would deploy fine and leave the integration dead. Run
    # `git pull` then `bin/secrets.sh shared` on the manager after the shared secret workflow.
    missing = sorted(k for k in GITHUB_APP_SECRETS if not _has(k))
    if flag and require_secrets and missing:
        raise SystemExit(f"[deploy].github_app needs the shared secrets {', '.join(missing)} "
                         "(shared secret workflow, then bin/secrets.sh shared)")
    return flag


def _github_edge(org: str, *, require_secrets: bool = True) -> bool:
    """[deploy].github_edge: route this org's GitHub webhooks through hl-edge.

    The core then accepts only edge-signed deliveries, so turn it on in the cutover window
    (edge deployed, route backfilled, App webhook URL switched to the edge). It needs the
    GitHub App itself and the org's derived edge token (bin/github-edge-token.sh).
    """
    flag = _load_toml(ROOT / "orgs" / org / "config.toml").get("deploy", {}).get("github_edge", False)
    if not isinstance(flag, bool):
        raise SystemExit(f"[deploy].github_edge must be true or false, got {flag!r}")
    if flag and not _github_app(org, require_secrets=require_secrets):
        raise SystemExit("[deploy].github_edge needs [deploy].github_app = true")
    if flag and require_secrets and not _has(f"{org}_github_edge_register_token"):
        raise SystemExit(f"[deploy].github_edge needs the {org}_github_edge_register_token secret "
                         "(bin/github-edge-token.sh, run by deploy.sh)")
    return flag


LIVE_SECRET = "realtime_api_key"
_LIVE_SECRET_NAME = re.compile(r"realtime_api_key(_[a-z0-9]+)?")


def _live_secret(org: str) -> str:
    """The docker secret this org's core mounts as its shared Live key.

    A docker secret is immutable and the bare `realtime_api_key` is create-only, so a
    replacement value gets a new versioned name (`realtime_api_key_<version>`) and each org
    moves to it on its own deploy: orgs/<org>/config.toml [deploy].live_secret, else
    base.toml [fleet].live_secret, else the bare name. bin/deploy.sh asks for this name
    through bin/live_secret.py and has it created before rendering.
    """
    fleet = _load_toml(ROOT / "base.toml").get("fleet", {})
    deploy = _load_toml(ROOT / "orgs" / org / "config.toml").get("deploy", {})
    name = deploy.get("live_secret", fleet.get("live_secret", LIVE_SECRET))
    if not isinstance(name, str) or not _LIVE_SECRET_NAME.fullmatch(name):
        raise SystemExit(f"{org}: live_secret must be realtime_api_key or "
                         f"realtime_api_key_<version>, got {name!r}")
    return name


def _merge_env(org: str, domain: str) -> dict[str, str]:
    """base.toml (shared) overlaid with orgs/<org>/config.toml (unique). Every key becomes
    an HL_* env var. A few are computed so the operator never hand-writes them."""
    base = _load_toml(ROOT / "base.toml").get("env", {})
    org_cfg = _load_toml(ROOT / "orgs" / org / "config.toml").get("env", {})
    if all(_has(k) for k in GOOGLE_SMTP):
        base = {**base, **_load_toml(ROOT / "base.toml").get("mail_google", {})}
    env = {**base, **org_cfg}
    # Computed, non-overridable — the per-org identity + wiring the substrate owns.
    env["HL_TENANT_ID"] = org
    env["LANGFUSE_TRACING_ENVIRONMENT"] = org
    env["HL_PG_DBNAME"] = f"hl_{org}"
    env["HL_PG_USER"] = org  # provision.sh creates a scoped role named <org> (pw = pg_password)
    env.setdefault("HL_PUBLIC_URL", f"https://{org}.{domain}")
    env["HL_HTTP_HOST"] = "0.0.0.0"
    env["HL_HTTP_PORT"] = "8080"
    # Shared PG is attached to the `hl-data` overlay, so every node reaches it by container name
    # (node-independent — no host-gateway/IP). Override in an org's config.toml for a managed/off-box PG.
    env["HL_PG_HOST"] = env.get("HL_PG_HOST", "shared-postgres-pgvector")
    env["HL_PG_PORT"] = env.get("HL_PG_PORT", "5432")
    env["HL_AUTH_ENABLED"] = "true"
    # Artifact blobs: the org's own bucket, named by bin/blobstore.py — set ONLY when the
    # org's keys exist (blobstore.py ensure ran), so an org without a blob store gets no
    # bucket and the app mounts no save_artifact rather than one that fails every call.
    if _has(f"{org}_blob_access_key"):
        env["HL_BLOB_BUCKET"] = f"hl-{org}"
    # Managed Slack keeps each workspace's bot token in the encrypted resource store; a core
    # with the flag on but no key refuses to boot, so without the org's key it stays off.
    if _has(f"{org}_resource_secret_key"):
        env.setdefault("HL_RESOURCE_SECRET_PROVIDER", "deployment")
        # Cores before #1148 require EXACTLY the Slack id, so the GitHub id is added
        # only for orgs that opt into the GitHub App.
        env.setdefault("HL_RESOURCE_SECRET_ENCRYPT_IDS",
                       '["channel:managed:slack", "mcp:integration:github"]'
                       if _github_app(org, require_secrets=False) else '["channel:managed:slack"]')
    else:
        env["HL_SLACK_MANAGED_INSTALL_ENABLED"] = "false"
    return {k: str(v) for k, v in env.items()}


def _secret_defs(
    org: str, *, only_targets: set[str] | None = None
) -> tuple[dict, list]:
    """The stack-level `secrets:` map (external, created by provision/deploy) + the per-service
    mount list (source=<org>_<key> or shared, target=stable file the shim reads).

    ``only_targets`` lets narrow maintenance services request the exact secret files they
    need instead of inheriting every core credential.
    """
    defs: dict = {}
    mounts: list = []
    # Checked before the loop so a flagged org without its token fails closed.
    github_edge = only_targets is None and _github_edge(org)
    for key, target in ORG_SECRETS.items():
        if key == "realtime_api_key":
            continue
        if only_targets is not None and target not in only_targets:
            continue
        name = f"{org}_{key}"
        if not _has(name):
            continue
        if key == "github_edge_register_token" and not github_edge:
            continue
        defs[name] = {"external": True}
        mounts.append({"source": name, "target": target})
    google_smtp = all(_has(k) for k in GOOGLE_SMTP)
    # The Slack client id and secret are one app's pair: an org that brings either keeps
    # its own app, never half of the official one.
    org_slack = any(m["target"].startswith("slack_client_") for m in mounts)
    # Narrow maintenance renders (only_targets) never mount the App, so they skip its checks.
    github_app = only_targets is None and _github_app(org)
    for key, target in SHARED_SECRETS.items():
        if only_targets is not None and target not in only_targets:
            continue
        source = key
        if key == LIVE_SECRET:
            source = _live_secret(org)
            # An org asked onto a versioned key must not silently roll without Live.
            if source != key and not _has(source):
                raise SystemExit(f"{org}: live_secret {source} does not exist "
                                 "(bin/secrets.sh shared-live <name> creates it)")
        if not _has(source):  # shared secrets keep their bare name
            continue
        if (key in GOOGLE_SMTP) != google_smtp and target.startswith("smtp_"):
            continue
        if any(m["target"] == target for m in mounts):  # the org's own value wins
            continue
        if org_slack and target.startswith("slack_client_"):
            continue
        if key in GITHUB_APP_SECRETS and not github_app:
            continue
        defs[source] = {"external": True}
        mounts.append({"source": source, "target": target})
    return defs, mounts


# The core's memory envelope. The numbers and the measurements behind them live in base.toml
# [fleet] (1280 limit / 768 reservation since CodeAct went fleet-wide: the core alone reached
# 764 MiB on acme, and 768 had already OOM-killed it twice). An org needs its own override
# only for something the fleet default does not cover.
# These are the fallbacks used when base.toml says nothing; keep them equal to base.toml so a
# missing key cannot quietly shrink every org. See _envelope() for the resolution order.
FLEET_LIMIT_MB = 1280      # base.toml [fleet].core_limit_mb
FLEET_RESERVE_MB = 768     # base.toml [fleet].core_reserve_mb
CORE_LIMIT_MB = FLEET_LIMIT_MB      # set in main(): fleet default, org [deploy] narrows it
CORE_RESERVE_MB = FLEET_RESERVE_MB  # ...same for [deploy].core_reserve_mb


def _envelope(fleet: dict, org_deploy: dict, org: str = "<org>") -> tuple[int, int]:
    """(limit_mb, reserve_mb) for the core: base.toml [fleet] default, org [deploy] override.

    Same shape as core_node_role — one fleet-wide number, narrowed per org — so retuning the
    whole fleet stays a one-line edit.

    Two guards, both fail closed:

      * a reservation above the limit is nonsense: swarm would book memory the cgroup can
        never hand out.
      * raising the limit WITHOUT raising the reservation is the dangerous one, because it is
        silent. Swarm bin-packs on reservations only and never looks at real usage, so the org
        would advertise 768 MiB to the scheduler while being entitled to consume 2048.
        Neighbours then get packed onto that node against a number that lies, and the node
        OOMs — the shape of #24. Whoever raises a limit has to say what the scheduler should
        believe.
    """
    fleet_limit = int(fleet.get("core_limit_mb", FLEET_LIMIT_MB))
    fleet_reserve = int(fleet.get("core_reserve_mb", FLEET_RESERVE_MB))
    org_limit = org_deploy.get("core_limit_mb")
    org_reserve = org_deploy.get("core_reserve_mb")
    limit = fleet_limit if org_limit is None else int(org_limit)
    reserve = fleet_reserve if org_reserve is None else int(org_reserve)
    if reserve > limit:
        raise SystemExit(
            f"{org}: core_reserve_mb ({reserve}) exceeds core_limit_mb ({limit})"
        )
    if limit > fleet_limit and org_reserve is None:
        raise SystemExit(
            f"{org}: core_limit_mb is raised to {limit}M but core_reserve_mb is unset, so the "
            f"org would still reserve {reserve}M. Swarm places tasks on reservations and never "
            f"on real usage, so neighbours would be packed onto the node against a number that "
            f"understates this org by {limit - reserve}M. Set core_reserve_mb in "
            f"orgs/{org}/config.toml [deploy] to what this org should actually book."
        )
    return limit, reserve


# The shared Postgres connection budget (hl-ops #81). Every org core holds connections to ONE
# server, so the fleet's worst case is a sum, and it outgrew max_connections=100 between two
# fleet-bot onboards nobody connected to the database's limit. Fallbacks mirror base.toml
# [fleet]; the per-core numbers come from each org's merged [env], i.e. what its core runs.
FLEET_PG_MAX_CONNECTIONS = 300   # base.toml [fleet].pg_max_connections
FLEET_PG_RESERVED = 30           # base.toml [fleet].pg_reserved_connections
# An env that does not pin the pools gets the app's pre-#81 defaults (pool 8, mem0 5), so a
# deleted pin reads as the expensive case rather than a free one.
_PG_POOL_MAX_UNSET = 8
_MEM0_PG_MAX_UNSET = 5


def _pg_core_ceiling(env: dict) -> int:
    """Most connections one core can hold at once: the app pool, mem0's pgvector pool, and
    one for the NullPool session engine's in-flight operation."""
    return (int(env.get("HL_PG_POOL_MAX", _PG_POOL_MAX_UNSET))
            + int(env.get("HL_MEM0_PG_MAX", _MEM0_PG_MAX_UNSET)) + 1)


def pg_budget(root: Path, new_orgs: tuple[str, ...] = ()) -> str | None:
    """None if every org's worst case fits the shared server, else an operator message.

    Counts orgs/*/config.toml, which matches the live *_core services 1:1 (checked against
    the manager 2026-10-04), plus `new_orgs` for an onboard that has not written its files
    yet — a new org gets base.toml's [env] alone.

    NOT a failure inside main(): render.py is also how db-backup, db-survey and db-inspect
    learn an org's PG wiring, and a full budget must never stop a backup. The two things that
    can move the sum are gated where they happen instead: an onboard (bot/orggen.py refuses)
    and a config edit (tests/test_render.py fails CI). Here it is a warning on every render.
    """
    base = _load_toml(root / "base.toml")
    fleet, base_env = base.get("fleet", {}), base.get("env", {})
    limit = int(fleet.get("pg_max_connections", FLEET_PG_MAX_CONNECTIONS))
    reserved = int(fleet.get("pg_reserved_connections", FLEET_PG_RESERVED))
    per_org = {
        cfg.parent.name: _pg_core_ceiling({**base_env, **_load_toml(cfg).get("env", {})})
        for cfg in sorted((root / "orgs").glob("*/config.toml"))
    }
    for org in new_orgs:
        per_org.setdefault(org, _pg_core_ceiling(base_env))
    need = sum(per_org.values()) + reserved
    if need <= limit:
        return None
    return (
        f"shared Postgres budget exceeded: {len(per_org)} org cores can hold up to "
        f"{need - reserved} connections, plus {reserved} reserved for superuser/fleetbot/"
        f"devboards/one-shots, is {need} > max_connections {limit}. Past this, whichever "
        f"core loses the race gets 'remaining connection slots are reserved' and drops the "
        f"turn (#81). Raise base.toml [fleet].pg_max_connections together with "
        f"shared-postgres/docker-compose.yml (and apply it on the manager), lower "
        f"HL_PG_POOL_MAX / HL_MEM0_PG_MAX, or put PgBouncer in front."
    )


PLACEMENT_HOSTNAME = None  # set in main() from orgs/<org>/config.toml [deploy].node_hostname
PLACEMENT_LABELS = ()      # set in main() from base.toml [fleet].core_node_labels + the org's
CORE_NODE_ROLE = "worker"  # set in main() from base.toml [fleet].core_node_role (org may override)
# How swarm replaces the core task. "start-first" keeps the old task serving until the new
# one passes its healthcheck; "stop-first" (swarm's default, and what this fleet ran before)
# kills it first and takes a short outage.
#
# THE COST OF start-first IS MEMORY, and it is not free on this fleet: during the roll BOTH
# tasks exist, so the node must satisfy core_reserve_mb TWICE for one org — 1536 MiB at the
# 768 default. The scheduler bin-packs on reservations and never looks at real usage (#24), so
# on a node already carrying the embedder's 700 MiB reservation this does not fit in 1.8 GiB.
# The failure mode is benign and loud rather than an outage: the new task stays unschedulable,
# the OLD one keeps serving, and the deploy fails on the smoke. An org on a tight node can set
# [deploy].update_order = "stop-first" to trade the mixed-version window back for a gap.
UPDATE_ORDER = "start-first"  # set in main() from [deploy].update_order


def _placement(role: str | None, hostname: str | None, labels=()) -> dict:
    """The `placement:` block, or {} when nothing constrains the core.

    Swarm ANDs the constraints: the fleet-wide role policy first (keeps cores off the manager),
    then an org's optional node pin narrowing it to one box, then any capability labels the
    org requires. All off -> no `placement:` key.

    A LABEL is the right way to say "this org needs a node that can do X"; a hostname pin
    says "this org lives on that box", and the two are not the same claim. The hostname pin
    silently becomes wrong the day the fleet grows or a node is replaced -- nothing notices,
    the org just keeps running wherever the name still resolves. A label follows the
    capability instead:

        docker node update --label-add landlock=true vmi3484979

    Live case: CodeAct's kernel boundary needs Landlock, which two of the three workers
    (kernel 5.10) do not have. `node_labels = ["landlock=true"]` is what keeps a
    CodeAct-enabled org on a node that can actually confine it. The core fails closed on a
    node that cannot, so this is scheduling hygiene rather than the security boundary.
    """
    constraints = [f"node.role=={role}"] if role else []
    if hostname:
        constraints.append(f"node.hostname=={hostname}")
    for label in labels or ():
        text = str(label).strip()
        if not text:
            continue
        # Swarm's equality operator is `==`, so `landlock=true` in config becomes
        # `node.labels.landlock==true`. A bare `key` asserts the label EXISTS, which swarm
        # spells as "not equal to empty". Writing `key==value` in config also works.
        if "=" not in text:
            constraints.append(f"node.labels.{text}!=")
            continue
        key, _, value = text.partition("=")
        constraints.append(f"node.labels.{key.rstrip('=')}=={value.lstrip('=')}")
    return {"placement": {"constraints": constraints}} if constraints else {}


def _node_labels(fleet: dict, org_deploy: dict) -> tuple[str, ...]:
    """Node labels a core requires: fleet policy first, then the org's own, de-duplicated.

    Same resolution shape as core_node_role, with one deliberate difference: an org NARROWS
    this, it cannot widen it. The fleet list is what keeps cores on nodes big enough to honour
    their own reservation, so letting `orgs/<org>/config.toml` drop it would hand back exactly
    the failure it exists to prevent (#24). An org that needs a further capability just adds it.

    De-duplication matters because the fleet list and an org's list legitimately overlap —
    sandbox already declares node_labels = ["landlock=true"] for CodeAct's kernel boundary, and
    that is a different claim about the same label. Emitting the constraint twice is harmless to
    swarm but makes the rendered spec a confusing thing to read during an incident.
    """
    seen: dict[str, None] = {}
    for label in tuple(fleet.get("core_node_labels") or ()) + tuple(org_deploy.get("node_labels") or ()):
        text = str(label).strip()
        if text:
            seen.setdefault(text, None)
    return tuple(seen)


def _service(
    command: list[str], env: dict, mounts: list, limit_mb: int, *, reserve_mb: int = 0, labels=None,
    rolling: bool = False,
) -> dict:
    svc = {
        "image": IMAGE_TAG,
        # The shim exports /run/secrets/* → HL_* then `exec "$@"` (the argv below, incl `hl`).
        "entrypoint": ["/usr/local/bin/hl-entry.sh"],
        "command": command,
        "environment": env,
        "secrets": mounts,
        "configs": [{"source": f"{ORG}_{ENTRY_NAME}", "target": "/usr/local/bin/hl-entry.sh", "mode": 0o555}],
        # `data` = the hl-data overlay carrying the shared PG (reachable by name on any node).
        "networks": ["backend", "traefik", "data"],
        "deploy": {
            "replicas": 1,
            # Placement = fleet role policy (base.toml [fleet].core_node_role — cores never on the
            # manager) AND an optional per-org node pin ([deploy].node_hostname), which is now just
            # a narrowing for orgs that need a specific box, not the only packing control.
            # (2026-07-13 fleet measurement: a core actually runs 364–530 MiB, peaks ~535; the old
            # 1300M limit predates the embedder decoupling.)
            **_placement(CORE_NODE_ROLE, PLACEMENT_HOSTNAME, PLACEMENT_LABELS),
            "restart_policy": {"condition": "any"},
            # Reservation is what swarm's scheduler actually accounts when placing tasks —
            # without it the pin was the only packing control. Limit stays above measured peaks.
            "resources": {
                "limits": {"memory": f"{limit_mb}M"},
                **({"reservations": {"memory": f"{reserve_mb}M"}} if reserve_mb else {}),
            },
        },
    }
    if rolling:
        # OPT-IN, because the other caller (render_memory_scope.py) renders a one-shot
        # maintenance job that serves no HTTP and must not be health-gated or rolled.
        #
        # Until this existed the org core had NO healthcheck and NO update_config, so swarm
        # ran its defaults: stop-first, failure_action=pause, no rollback. A task counted as
        # "running" the moment its process started — swarm never knew whether the app came up —
        # and deploy.sh's own comments claimed an "old task kept by swarm" that nothing
        # configured. A bad image took the service down and left it down.
        port = env.get("HL_HTTP_PORT", "8080")
        svc["healthcheck"] = {
            # /readyz, not /healthz: readiness dials the operational Postgres, while /healthz
            # is dependency-free liveness that stays green with every authenticated route
            # blocked. curl ships in the image (Dockerfile installs it for lark-cli).
            "test": ["CMD-SHELL", f"curl -fsS --max-time 5 http://localhost:{port}/readyz || exit 1"],
            "interval": "10s",
            "timeout": "5s",
            # 90 s of CONSECUTIVE failures before swarm kills a running core. At 6 (60 s) a
            # core whose shared Postgres sat behind a Tailscale flap, or whose pool was busy,
            # was killed while healthy (hl-ops #162: acme exit 137, OOMKilled=false) — and a
            # restart fixes neither. `monitor` (below) must outlast start_period + retries*interval.
            "retries": 9,
            # Generous: a cold core loads the fastembed model before it can answer /readyz.
            # Too short here and swarm would kill a task that was merely still booting.
            "start_period": "120s",
        }
        # ROLLBACK IS NOT A SAFETY NET FOR A SCHEMA-BREAKING RELEASE. Reverting means
        # putting the PREVIOUS image in front of a schema that has already migrated past
        # it — an org stuck in a combination that cannot run at all, which is strictly
        # worse than a roll that stopped. So a downtime release pauses instead and waits
        # for a human, who can roll forward or restore the dump deploy.sh just took.
        # It also forces stop-first: a release on this path has already quiesced the org,
        # and start-first would ask the node for a second task's worth of memory to bring
        # back something that is deliberately down.
        order = "stop-first" if NO_ROLLBACK else UPDATE_ORDER
        svc["deploy"]["update_config"] = {
            "order": order,
            "failure_action": "pause" if NO_ROLLBACK else "rollback",
            "delay": "5s",
            # Longer than start_period + retries*interval (120 s + 9*10 s = 210 s), or the
            # monitor window closes while the new task is still legitimately booting — or
            # before swarm has had the chance to call it unhealthy — and every deploy
            # "succeeds" without being checked.
            "monitor": "240s",
            "max_failure_ratio": 0,
        }
        svc["deploy"]["rollback_config"] = {
            # pause, not rollback: rolling back a rollback is a loop.
            "order": order,
            "failure_action": "pause",
            "delay": "5s",
            "monitor": "240s",
        }
    if labels:
        svc["deploy"]["labels"] = labels
    return svc


# The paths core answers when the webui sidecar owns the rest of the host. Everything here is
# an API, a machine callback, or a link core itself hands out; every other path is a console
# page and goes to the webui. Keep in step with stevin-webui src/lib/router.ts (CORE_PATH).
CORE_PATHS = (
    "PathPrefix(`/api/`)", "PathPrefix(`/auth/`)", "PathPrefix(`/webhook/`)",
    "PathPrefix(`/static/`)", "PathPrefix(`/docs`)", "Path(`/openapi.json`)",
    "Path(`/healthz`)", "Path(`/readyz`)", "Path(`/version`)",
    # Vendor OAuth redirect URI, and the one-time deep link chat cards carry (spent server-side).
    # $$: `docker stack deploy` interpolates the rendered file; Traefik receives a literal $.
    "Path(`/mcps/oauth/callback`)", "PathRegexp(`^/mcps/[^/]+/authorize$$`)",
    "Path(`/live/manifest.webmanifest`)",
)
# Above any rule-length default (Traefik's default priority is the rule's length).
CORE_PRIORITY = "10000"


def _whatsapp_service(org: str, image: str, node_hostname: str) -> dict:
    """Per-org single-core HIDE-whatsapp sidecar (opt-in via [deploy].whatsapp_sidecar).

    Runs only on the org's private `backend` overlay network, mounts `<org>_wa_bridge_token`
    and persistent `<org>_wa_data` volume, and pins to `whatsapp_node` with stop-first
    updates so two Baileys sockets never fight over one WhatsApp session.
    """
    return {
        "image": image,
        "entrypoint": ["sh", "-c"],
        # $$: `docker stack deploy` interpolates the rendered file; sh receives a literal $.
        "command": [
            'export WA_BRIDGE_TOKEN="$$(tr -d \'\\r\\n\' < /run/secrets/wa_bridge_token)" '
            "&& exec node src/index.js"
        ],
        "environment": {
            "WA_PORT": "8091",
            "WA_BIND": "0.0.0.0",
            "WA_DATA_DIR": "/data",
            "WA_MEDIA_DIR": "/data/media",
            "HL_WEBHOOK_URL": "http://core:8080/webhook/wa",
        },
        "secrets": [{"source": f"{org}_wa_bridge_token", "target": "wa_bridge_token"}],
        "networks": ["backend"],
        "volumes": [{"type": "volume", "source": "wa_data", "target": "/data"}],
        "deploy": {
            "replicas": 1,
            "placement": {"constraints": [f"node.hostname=={node_hostname}"]},
            "restart_policy": {"condition": "any", "delay": "5s"},
            "resources": {"limits": {"memory": "512M"}, "reservations": {"memory": "128M"}},
            "update_config": {"order": "stop-first", "failure_action": "pause", "monitor": "5s"},
            "rollback_config": {"order": "stop-first", "failure_action": "pause"},
        },
    }


def _webui_service(image: str, labels: dict[str, str]) -> dict:
    """The console front end: static files only, so no secrets, no HL_* env, no database.

    Same role policy as core (off the manager) but none of core's node labels — it needs no
    Landlock and no big box. start-first with rollback: two nginx tasks fit anywhere, and the
    image's own HEALTHCHECK (/__webui/health) gates the roll.
    """
    return {
        "image": image,
        "networks": ["traefik"],
        "deploy": {
            "replicas": 1,
            **_placement(CORE_NODE_ROLE, None),
            "restart_policy": {"condition": "any"},
            "resources": {"limits": {"memory": "64M"}, "reservations": {"memory": "32M"}},
            "update_config": {"order": "start-first", "failure_action": "rollback", "delay": "5s",
                              "monitor": "30s", "max_failure_ratio": 0},
            "rollback_config": {"order": "start-first", "failure_action": "pause"},
            "labels": labels,
        },
    }


def _webui_labels(org: str, domain: str) -> dict[str, str]:
    """The webui sidecar takes the host's catch-all router; core's path router outranks it."""
    return {
        "traefik.enable": "true",
        f"traefik.http.routers.{org}.rule": f"Host(`{org}.{domain}`)",
        f"traefik.http.routers.{org}.entrypoints": "websecure",
        f"traefik.http.routers.{org}.tls": "true",
        f"traefik.http.routers.{org}.service": f"{org}-webui",
        f"traefik.http.services.{org}-webui.loadbalancer.server.port": "8080",
    }


def _core_labels(org: str, domain: str, legacy_domain: str = "", webui: bool = False) -> dict[str, str]:
    """Traefik routes by label on the core service only (:8080 console). Feishu runs over
    an OUTBOUND websocket inside `hl run`, so no other ingress is needed.

    An org that has moved off legacy_domain keeps its old host: browsers are redirected
    (sign-in would otherwise fail, the nonce cookie being host-only), while the paths outside
    senders call are served directly, because a POST sender may not follow a redirect. The
    hooks router wins on rule length, Traefik's default priority.
    """
    host = f"{org}.{domain}"
    if webui:
        # With the webui sidecar the host's catch-all router lives on the webui service
        # (_webui_labels); core keeps only its own paths, at a priority above that router.
        core = f"{org}-core"
        labels = {
            "traefik.enable": "true",
            f"traefik.http.routers.{core}.rule": f"Host(`{host}`) && ({' || '.join(CORE_PATHS)})",
            f"traefik.http.routers.{core}.entrypoints": "websecure",
            f"traefik.http.routers.{core}.tls": "true",
            f"traefik.http.routers.{core}.priority": CORE_PRIORITY,
            f"traefik.http.routers.{core}.service": org,
            f"traefik.http.services.{org}.loadbalancer.server.port": "8080",
        }
    else:
        labels = {
            "traefik.enable": "true",
            f"traefik.http.routers.{org}.rule": f"Host(`{host}`)",
            f"traefik.http.routers.{org}.entrypoints": "websecure",
            f"traefik.http.routers.{org}.tls": "true",
            f"traefik.http.services.{org}.loadbalancer.server.port": "8080",
        }
    if not legacy_domain or legacy_domain == domain:
        return labels
    old = f"{org}.{legacy_domain}"
    redirect, hooks = f"{org}-legacy", f"{org}-legacy-hooks"
    if not webui:
        labels[f"traefik.http.routers.{org}.service"] = org
    labels.update({
        f"traefik.http.routers.{redirect}.rule": f"Host(`{old}`)",
        f"traefik.http.routers.{redirect}.entrypoints": "websecure",
        f"traefik.http.routers.{redirect}.tls": "true",
        f"traefik.http.routers.{redirect}.service": org,
        f"traefik.http.routers.{redirect}.middlewares": redirect,
        f"traefik.http.middlewares.{redirect}.redirectregex.regex": f"^https?://{old}/(.*)",
        # $$: `docker stack deploy` interpolates the rendered file, and Traefik needs a literal ${1}.
        f"traefik.http.middlewares.{redirect}.redirectregex.replacement": f"https://{host}/$${{1}}",
        f"traefik.http.middlewares.{redirect}.redirectregex.permanent": "false",
        f"traefik.http.routers.{hooks}.rule":
            f"Host(`{old}`) && (PathPrefix(`/webhook/`) || PathPrefix(`/api/phone/`))",
        f"traefik.http.routers.{hooks}.entrypoints": "websecure",
        f"traefik.http.routers.{hooks}.tls": "true",
        f"traefik.http.routers.{hooks}.service": org,
    })
    return labels


def main() -> None:
    global ORG, IMAGE_TAG, PLACEMENT_HOSTNAME, PLACEMENT_LABELS, CORE_NODE_ROLE
    global CORE_LIMIT_MB, CORE_RESERVE_MB, UPDATE_ORDER
    ORG, IMAGE_TAG = sys.argv[1], sys.argv[2]
    org_deploy = _load_toml(ROOT / "orgs" / ORG / "config.toml").get("deploy", {})
    fleet = _load_toml(ROOT / "base.toml").get("fleet", {})
    PLACEMENT_HOSTNAME = org_deploy.get("node_hostname")
    PLACEMENT_LABELS = _node_labels(fleet, org_deploy)
    CORE_LIMIT_MB, CORE_RESERVE_MB = _envelope(fleet, org_deploy, ORG)
    # Fleet policy, overridable per org. `.get` with the fleet value as default so an org that sets
    # node_role = "" really disables the constraint (distinct from the key being absent).
    CORE_NODE_ROLE = org_deploy.get("node_role", fleet.get("core_node_role", "worker"))
    UPDATE_ORDER = org_deploy.get("update_order", fleet.get("update_order", "start-first"))
    if UPDATE_ORDER not in ("start-first", "stop-first"):
        sys.exit(f"{ORG}: [deploy].update_order must be start-first or stop-first, "
                 f"got {UPDATE_ORDER!r}")
    domain = org_deploy.get("domain", fleet.get("domain", "<DOMAIN>"))

    env = _merge_env(ORG, domain)
    budget = pg_budget(ROOT)
    if budget:
        print(f"WARNING: {budget}", file=sys.stderr)
    ola_runtime = org_deploy.get("ola_runtime", False)
    if not isinstance(ola_runtime, bool):
        sys.exit(f"{ORG}: [deploy].ola_runtime must be boolean")
    if ola_runtime:
        if not PLACEMENT_HOSTNAME or UPDATE_ORDER != "stop-first":
            sys.exit(f"{ORG}: Ola runtime requires node_hostname and stop-first updates")
        env["HL_OLA_RUNTIME_LOCK_DIR"] = "/app/data/ola-runtime"
    # The fleet default ([fleet].webui) turns the sidecar on for every org that does not say
    # otherwise; an org's own [deploy].webui always wins. A DEFAULTED webui is further gated on
    # the org's core actually serving the webui's API (core >= main-a557b51): deploy.sh probes
    # /api/login-options and passes HL_WEBUI_CORE_OK=0 when it 404s, so an org on an old core
    # keeps the Jinja pages instead of a console that cannot sign in.
    if "webui" in org_deploy:
        webui = org_deploy["webui"]
    else:
        webui = fleet.get("webui", False)
        if webui is True and os.environ.get("HL_WEBUI_CORE_OK", "1") == "0":
            webui = False
    if not isinstance(webui, bool):
        sys.exit(f"{ORG}: [deploy].webui must be boolean")
    webui_image = org_deploy.get("webui_image", fleet.get("webui_image", ""))
    if webui and not webui_image:
        sys.exit(f"{ORG}: [deploy].webui needs an image — set [fleet].webui_image in base.toml "
                 f"or [deploy].webui_image")
    whatsapp_sidecar = org_deploy.get("whatsapp_sidecar", False)
    if not isinstance(whatsapp_sidecar, bool):
        sys.exit(f"{ORG}: [deploy].whatsapp_sidecar must be boolean")
    whatsapp_node = org_deploy.get("whatsapp_node", "")
    whatsapp_image = org_deploy.get("whatsapp_image", fleet.get("whatsapp_image", ""))
    if whatsapp_sidecar:
        if not isinstance(whatsapp_node, str) or not whatsapp_node.strip():
            sys.exit(f"{ORG}: [deploy].whatsapp_sidecar requires [deploy].whatsapp_node")
        if not whatsapp_image:
            sys.exit(f"{ORG}: [deploy].whatsapp_sidecar needs an image — set [fleet].whatsapp_image "
                     f"in base.toml or [deploy].whatsapp_image")
        if not _has(f"{ORG}_wa_bridge_token"):
            sys.exit(f"{ORG}: [deploy].whatsapp_sidecar needs the {ORG}_wa_bridge_token secret")
        env["HL_WA_ENABLED"] = "true"
        env["HL_WA_BRIDGE_URL"] = "http://whatsapp:8091"

    secret_defs, mounts = _secret_defs(ORG)
    core_labels = _core_labels(ORG, domain, fleet.get("legacy_domain", ""), webui=webui)

    stack = {
        # Latest main runs ONE service — `hl run` starts all configured channels (Feishu WS +
        # console) and drives ingest internally. There is no separate watch/ingest-notion command
        # anymore (removed after 071b1e8), so no watcher/notion services.
        "services": {
            "core": _service(["hl", "run"], env, mounts, CORE_LIMIT_MB,
                             reserve_mb=CORE_RESERVE_MB, labels=core_labels, rolling=True),
        },
        "networks": {
            "backend": {"driver": "overlay"},
            "traefik": {"external": True, "name": "traefik-public"},
            "data": {"external": True, "name": "hl-data"},
        },
        "secrets": secret_defs,
        "configs": {
            # Relative on purpose: render may run inside the app image (Python 3.12), but
            # `docker stack deploy` reads this file on the HOST. deploy.sh cd's to the hl-ops
            # root first, so a repo-relative path resolves correctly there.
            f"{ORG}_{ENTRY_NAME}": {"file": "./bin/hl-entry.sh"},
        },
    }
    if webui:
        stack["services"]["webui"] = _webui_service(webui_image, _webui_labels(ORG, domain))
    if whatsapp_sidecar:
        stack["services"]["whatsapp"] = _whatsapp_service(ORG, whatsapp_image, whatsapp_node.strip())
        stack.setdefault("volumes", {})["wa_data"] = {"name": f"{ORG}_wa_data"}
    if ola_runtime:
        volume = f"{ORG}_ola_runtime"
        stack.setdefault("volumes", {})["ola_runtime"] = {"name": volume}
        stack["services"]["core"]["volumes"] = [
            {"type": "volume", "source": "ola_runtime", "target": "/app/data/ola-runtime"},
        ]
    json.dump(stack, sys.stdout, indent=2)


if __name__ == "__main__":
    main()
