"""Fleet-bot configuration — env + docker-secret files, resolved once at process start.

Secrets follow the fleet convention: mounted at /run/secrets/<name> (stack.yml), never in
env where `docker inspect` would show them. Env holds only non-secret wiring. Fail-closed:
a missing required value aborts boot with a message naming exactly what to set.
"""
from __future__ import annotations

import os
import re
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
    # --- Slack identity (the bot's OWN single-workspace app, Socket Mode) ---
    slack_bot_token: str   # xoxb-… — posts, updates, opens operator DMs
    slack_app_token: str   # xapp-… with connections:write — the outbound socket
    slack_team_id: str     # the one workspace the bot serves (T…); checked on every event

    # --- authz: ALL gates must pass (deny-by-default) ---
    ops_chat_id: str                  # the one private ops channel the bot acts in (C…)
    allowed_user_ids: frozenset[str]  # operators allowed to command + confirm (U…)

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


_TEAM_RE = re.compile(r"T[A-Z0-9]{2,}")
_CHANNEL_RE = re.compile(r"[CG][A-Z0-9]{2,}")
_USER_RE = re.compile(r"[UW][A-Z0-9]{2,}")


def _slack_ids() -> tuple[str, str, frozenset[str]]:
    """Workspace, ops channel and operators — stable Slack ids, never display names.
    Fail-closed: anything missing or not shaped like the id it claims to be aborts boot."""
    team = os.environ.get("FLEETBOT_SLACK_TEAM_ID", "").strip()
    channel = os.environ.get("FLEETBOT_OPS_CHANNEL_ID", "").strip()
    users = frozenset(filter(None, (
        s.strip() for s in os.environ.get("FLEETBOT_ALLOWED_USER_IDS", "").split(","))))
    if not team or not channel or not users:
        raise SystemExit(
            "fleet bot: FLEETBOT_SLACK_TEAM_ID, FLEETBOT_OPS_CHANNEL_ID and "
            "FLEETBOT_ALLOWED_USER_IDS are required "
            "(deny-by-default authz — an unconfigured bot must not act)"
        )
    bad = ([f"FLEETBOT_SLACK_TEAM_ID={team}"] if not _TEAM_RE.fullmatch(team) else []) \
        + ([f"FLEETBOT_OPS_CHANNEL_ID={channel}"] if not _CHANNEL_RE.fullmatch(channel) else []) \
        + [f"FLEETBOT_ALLOWED_USER_IDS entry {u}" for u in sorted(users)
           if not _USER_RE.fullmatch(u)]
    if bad:
        raise SystemExit("fleet bot: not a Slack id: " + "; ".join(bad))
    return team, channel, users


def _slack_token(name: str, prefix: str) -> str:
    token = _secret(name)
    if not token.startswith(prefix):
        raise SystemExit(f"fleet bot: secret {name} is not a {prefix}… token")
    return token


def load() -> Config:
    # Must be a host-bind path identical inside/outside the container (stack.yml) —
    # deploy.sh bind-mounts it into `docker run`, which the HOST daemon resolves.
    repo_dir = Path(os.environ.get("FLEETBOT_REPO_DIR", "/opt/hl-fleet/hl-ops"))
    registry = os.environ.get(
        "FLEETBOT_REGISTRY", "ghcr.io/seekmi-technologies/hidden-layer"
    )
    team_id, ops_chat_id, allowed = _slack_ids()
    return Config(
        slack_bot_token=_slack_token("fleetbot_slack_bot_token", "xoxb-"),
        slack_app_token=_slack_token("fleetbot_slack_app_token", "xapp-"),
        slack_team_id=team_id,
        ops_chat_id=ops_chat_id,
        allowed_user_ids=allowed,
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
