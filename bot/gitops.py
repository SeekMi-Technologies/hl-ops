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


def image_channel(repo_dir: Path, org: str) -> str:
    """[deploy].image_channel from the org's config.toml — "main" unless it opts out."""
    import tomllib

    cfg_path = repo_dir / "orgs" / org / "config.toml"
    try:
        with cfg_path.open("rb") as fh:
            data = tomllib.load(fh)
        return str(data.get("deploy", {}).get("image_channel", "main"))
    except FileNotFoundError:
        return "main"
