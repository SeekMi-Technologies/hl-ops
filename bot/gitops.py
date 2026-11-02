"""Git operations on the bot's working clone of hl-ops.

The clone lives on a volume (FLEETBOT_REPO_DIR) and doubles as the source of truth the
bot reads (orgs/*, base.toml) and the audit trail it writes: every onboarding is a commit
naming the requester, pushed BEFORE provisioning runs. `[skip ci]` keeps the orgs/** push
trigger from racing a redeploy of a not-yet-provisioned org (deploy.yml also guards).
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from .config import Config

log = logging.getLogger("fleetbot.git")


class GitError(Exception):
    pass


async def _git(cfg: Config, *args: str) -> str:
    env_ssh = (
        f"ssh -i {cfg.git_ssh_key_path} -o IdentitiesOnly=yes "
        "-o StrictHostKeyChecking=accept-new"
    )
    proc = await asyncio.create_subprocess_exec(
        "git", "-C", str(cfg.repo_dir), *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env={"GIT_SSH_COMMAND": env_ssh, "HOME": "/tmp",
             "GIT_AUTHOR_NAME": "hl fleet bot", "GIT_AUTHOR_EMAIL": "fleetbot@olatech.ai",
             "GIT_COMMITTER_NAME": "hl fleet bot",
             "GIT_COMMITTER_EMAIL": "fleetbot@olatech.ai"},
    )
    out, _ = await proc.communicate()
    text = out.decode(errors="replace")
    if proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed:\n{text[-800:]}")
    return text


async def ensure_clone(cfg: Config) -> None:
    if not (cfg.repo_dir / ".git").exists():
        cfg.repo_dir.parent.mkdir(parents=True, exist_ok=True)
        proc = await asyncio.create_subprocess_exec(
            "git", "clone", cfg.remote_url, str(cfg.repo_dir),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env={"GIT_SSH_COMMAND":
                 f"ssh -i {cfg.git_ssh_key_path} -o IdentitiesOnly=yes "
                 "-o StrictHostKeyChecking=accept-new",
                 "HOME": "/tmp"},
        )
        out, _ = await proc.communicate()
        if proc.returncode != 0:
            raise GitError(f"clone failed:\n{out.decode(errors='replace')[-800:]}")
        log.info("cloned %s → %s", cfg.remote_url, cfg.repo_dir)


async def refresh(cfg: Config) -> None:
    """Bring the clone up to date before any read or write decision."""
    await _git(cfg, "fetch", "origin", "main")
    await _git(cfg, "reset", "--hard", "origin/main")
    # Drop uncommitted org dirs left by a crashed or dry-run flow — reset --hard
    # keeps untracked files, and a stale orgs/<slug>/ would wedge that slug forever.
    await _git(cfg, "clean", "-fd", "--", "orgs")


async def commit_and_push(cfg: Config, *, paths: list[str], message: str) -> str:
    """Commit the given paths and push; one rebase-retry on a push race. Returns sha."""
    await _git(cfg, "add", "--", *paths)
    await _git(cfg, "commit", "-m", message)
    sha = (await _git(cfg, "rev-parse", "--short", "HEAD")).strip()
    try:
        await _git(cfg, "push", "origin", "HEAD:main")
    except GitError:
        log.info("push raced; rebasing once and retrying")
        await _git(cfg, "pull", "--rebase", "origin", "main")
        await _git(cfg, "push", "origin", "HEAD:main")
    return sha


def list_orgs(repo_dir: Path) -> list[str]:
    orgs_dir = repo_dir / "orgs"
    if not orgs_dir.exists():
        return []
    return sorted(p.name for p in orgs_dir.iterdir()
                  if (p / "config.toml").exists())


def _load_toml(path: Path) -> dict:
    import tomllib

    try:
        with path.open("rb") as fh:
            return tomllib.load(fh)
    except FileNotFoundError:
        return {}


def image_channel(repo_dir: Path, org: str) -> str:
    """[deploy].image_channel from the org's config.toml — "main" unless it opts out."""
    data = _load_toml(repo_dir / "orgs" / org / "config.toml")
    return str(data.get("deploy", {}).get("image_channel", "main"))


def org_domain(repo_dir: Path, org: str) -> str:
    """The domain an org's console is served on: the org's own [deploy].domain, else
    base.toml [fleet].domain — the same rule bin/render.py and provision.sh/deploy.sh
    apply, so the bot names the host Traefik actually routes. An org that does not exist
    yet (a deploy confirm card) resolves to the fleet domain, which is where it will land."""
    own = _load_toml(repo_dir / "orgs" / org / "config.toml").get("deploy", {}).get("domain")
    if own:
        return str(own)
    return str(_load_toml(repo_dir / "base.toml").get("fleet", {}).get("domain", "<DOMAIN>"))


def org_url(repo_dir: Path, org: str) -> str:
    """https://<org>.<domain> — the org's console (and HL_PUBLIC_URL, render.py)."""
    return f"https://{org}.{org_domain(repo_dir, org)}"
