"""Fleet-bot configuration — env + docker-secret files, resolved once at process start.

Secrets follow the fleet convention: mounted at /run/secrets/<name> (stack.yml), never in
env where `docker inspect` would show them. Env holds only non-secret wiring. Fail-closed:
a missing required value aborts boot with a message naming exactly what to set.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from .mailer import SmtpSettings

SECRETS_DIR = Path(os.environ.get("FLEETBOT_SECRETS_DIR", "/run/secrets"))


def _secret(name: str, *, required: bool = True) -> str:
    path = SECRETS_DIR / name
    if path.exists():
        return path.read_text().strip()
    # Local/dev fallback: FLEETBOT_<NAME> env (dry-run without swarm secrets).
    value = os.environ.get(f"FLEETBOT_{name.upper()}", "")
    if not value and required:
        raise SystemExit(f"fleet bot: missing secret {path} (or FLEETBOT_{name.upper()})")
    return value


def _dotenv(text: str) -> dict[str, str]:
    """KEY=value lines → dict; only CONTABO_* keys pass, so the secret can never smuggle
    PATH or another variable into the provisioning subprocesses."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            if key.strip().startswith("CONTABO_"):
                out[key.strip()] = value.strip().strip("\"'")
    return out


@dataclass(frozen=True)
class Config:
    # --- Feishu identity (the bot's OWN internal app, pre-created in the SeekMi tenant) ---
    feishu_app_id: str
    feishu_app_secret: str
    feishu_domain: str  # "feishu" | "lark"

    # --- authz: BOTH gates must pass (deny-by-default) ---
    ops_chat_id: str                 # the one group chat the bot acts in (oc_*)
    allowed_open_ids: frozenset[str]  # operators allowed to command + confirm

    # --- fleet powers (used by provision/upgrade subprocesses) ---
    pg_admin_url: str
    pg_host: str
    pg_port: str
    age_key: str        # age PRIVATE key content → SOPS_AGE_KEY for provision.sh
    ghcr_token: str     # read:packages — image tag resolution + docker login
    ghcr_user: str
    git_ssh_key_path: Path  # hl-ops write deploy key (mounted secret file, used via GIT_SSH_COMMAND)
    # Contabo management API credentials (CONTABO_* dotenv) for bin/blobstore.py — the
    # per-org artifact bucket + user. Empty ⇒ orgs provision without a blob store.
    contabo_env: dict[str, str]

    # --- repo/fleet wiring ---
    repo_dir: Path      # working clone of hl-ops (volume)
    remote_url: str     # ssh remote for pushes
    registry: str       # e.g. ghcr.io/seekmi-technologies/hidden-layer
    # No domain here: an org's host comes from the repo (gitops.org_url), the same
    # [deploy].domain → base.toml [fleet].domain rule render.py applies.

    # --- optional: live per-worker stats over SSH (absent key ⇒ manager-local only) ---
    # Node capacity + task placement always come from the manager; this key only unlocks
    # LIVE cpu/mem on worker nodes. A dedicated key (not the git deploy key) that can reach
    # each worker's docker — see README §G "per-worker stats" for the trust-model note.
    node_ssh_user: str
    node_ssh_key_path: Path | None      # None = remote live stats disabled
    node_known_hosts_path: Path         # TOFU pin store on the persisted volume

    # bounded JSON op-history (durations can't be re-derived from swarm — persist them);
    # on the volume but OUTSIDE the git clone so a deploy's `git reset` can't clobber it.
    metrics_path: Path

    dry_run: bool = False
    poll_interval_s: float = field(default=5.0)

    # --- self-serve registration (#160): OFF unless both are set ---
    signup_api_url: str = ""   # e.g. https://stevinhq.com (the landing page's /api/ops/*)
    signup_token: str = ""     # bearer token; same value as the Pages secret OPS_API_TOKEN
    smtp: SmtpSettings = field(default_factory=SmtpSettings)

    @property
    def signups_enabled(self) -> bool:
        return bool(self.signup_api_url and self.signup_token)

    @property
    def remote_stats_enabled(self) -> bool:
        return self.node_ssh_key_path is not None

    @property
    def registry_package(self) -> tuple[str, str]:
        """("seekmi-technologies", "hidden-layer") from the registry ref."""
        _, _, rest = self.registry.partition("ghcr.io/")
        owner, _, package = rest.partition("/")
        return owner, package


def load() -> Config:
    # Must be a host-bind path identical inside/outside the container (stack.yml) —
    # deploy.sh bind-mounts it into `docker run`, which the HOST daemon resolves.
    repo_dir = Path(os.environ.get("FLEETBOT_REPO_DIR", "/opt/hl-fleet/hl-ops"))
    registry = os.environ.get(
        "FLEETBOT_REGISTRY", "ghcr.io/seekmi-technologies/hidden-layer"
    )
    allowed = frozenset(
        filter(None, (s.strip() for s in
                      os.environ.get("FLEETBOT_ALLOWED_OPEN_IDS", "").split(",")))
    )
    ops_chat_id = os.environ.get("FLEETBOT_OPS_CHAT_ID", "")
    if not ops_chat_id or not allowed:
        raise SystemExit(
            "fleet bot: FLEETBOT_OPS_CHAT_ID and FLEETBOT_ALLOWED_OPEN_IDS are required "
            "(deny-by-default authz — an unconfigured bot must not act)"
        )
    return Config(
        feishu_app_id=os.environ.get("FLEETBOT_FEISHU_APP_ID", "")
        or _secret("fleetbot_feishu_app_id"),
        feishu_app_secret=_secret("fleetbot_feishu_app_secret"),
        feishu_domain=os.environ.get("FLEETBOT_FEISHU_DOMAIN", "feishu"),
        ops_chat_id=ops_chat_id,
        allowed_open_ids=allowed,
        pg_admin_url=_secret("fleetbot_pg_admin_url"),
        pg_host=os.environ.get("FLEETBOT_PG_HOST", "")
        or _secret("fleetbot_pg_host", required=False)
        or "shared-postgres-pgvector",
        pg_port=os.environ.get("FLEETBOT_PG_PORT", "5432"),
        age_key=_secret("fleetbot_age_key"),
        ghcr_token=_secret("fleetbot_ghcr_token"),
        ghcr_user=os.environ.get("FLEETBOT_GHCR_USER", "seekmi-fleet-bot"),
        git_ssh_key_path=SECRETS_DIR / "fleetbot_git_ssh_key",
        contabo_env=_dotenv(_secret("fleetbot_contabo_env", required=False)),
        repo_dir=repo_dir,
        remote_url=os.environ.get(
            "FLEETBOT_REMOTE_URL", "git@github.com:SeekMi-Technologies/hl-ops.git"
        ),
        registry=registry,
        node_ssh_user=os.environ.get("FLEETBOT_NODE_SSH_USER", "hlops"),
        node_ssh_key_path=(node_key if (node_key := SECRETS_DIR / "fleetbot_node_ssh_key")
                           .exists() else None),
        node_known_hosts_path=Path(os.environ.get(
            "FLEETBOT_NODE_KNOWN_HOSTS", str(repo_dir.parent / "node_known_hosts"))),
        metrics_path=Path(os.environ.get(
            "FLEETBOT_METRICS_PATH", str(repo_dir.parent / "fleetbot-metrics.json"))),
        dry_run=os.environ.get("FLEETBOT_DRY_RUN", "") not in ("", "0", "false"),
        signup_api_url=os.environ.get("FLEETBOT_SIGNUP_API", "").rstrip("/"),
        signup_token=_secret("fleetbot_signup_token", required=False),
        smtp=SmtpSettings(
            host=os.environ.get("FLEETBOT_SMTP_HOST", SmtpSettings.host),
            port=int(os.environ.get("FLEETBOT_SMTP_PORT", SmtpSettings.port)),
            sender=os.environ.get("FLEETBOT_SMTP_FROM", SmtpSettings.sender),
            reply_to=os.environ.get("FLEETBOT_SMTP_REPLY_TO", SmtpSettings.reply_to),
        ),
    )
