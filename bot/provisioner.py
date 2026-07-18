"""Run bin/provision.sh / bin/deploy.sh as subprocesses, streaming stage progress.

The bot container has the docker socket, the age key, and PG admin creds — the same
powers an operator shell on the manager has, exercised through the same scripts. Stage
markers are parsed from the scripts' existing stdout lines (no script changes needed):

    "ensuring role + database"  → db
    "  secret " / "rotated"     → secrets      (secrets.sh output)
    "init schema in"            → schema
    "deploying "                → deploy       (deploy.sh)
    "smoke: "                   → smoke
    "bootstrapping admin"       → admin
"""
from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable

from .config import Config

log = logging.getLogger("fleetbot.provision")

_MARKERS: list[tuple[str, str]] = [
    ("ensuring role + database", "db"),
    ("ensuring pgvector extension", "db"),
    ("secret ", "secrets"),
    ("rotated ", "secrets"),
    ("kept ", "secrets"),
    ("init schema in", "schema"),
    ("deploying ", "deploy"),
    ("smoke: ", "smoke"),
    ("bootstrapping admin", "admin"),
]

# deprovision.sh markers. One marker per stage transition: "stack " also matches the
# "stack <org> already gone" idempotent path, "database " matches both "dropping
# database" and "database … already gone" (role drop stays in the db stage).
_DEPROVISION_MARKERS: list[tuple[str, str]] = [
    ("stack ", "stack"),
    ("removing secrets", "secrets"),
    ("database ", "db"),
]


class ProvisionError(Exception):
    def __init__(self, stage: str, log_tail: str):
        super().__init__(f"failed at stage {stage}")
        self.stage = stage
        self.log_tail = log_tail


async def _run_script(
    cfg: Config,
    argv: list[str],
    on_stage: Callable[[str], None],
    *,
    start_stage: str,
    markers: list[tuple[str, str]] = _MARKERS,
) -> None:
    env = {
        **{k: v for k, v in os.environ.items() if k in ("PATH", "HOME")},
        "SOPS_AGE_KEY": cfg.age_key,
        "PG_ADMIN_URL": cfg.pg_admin_url,
        "PG_HOST": cfg.pg_host,
        "PG_PORT": cfg.pg_port,
    }
    if cfg.dry_run:
        log.info("DRY RUN — would exec: %s", " ".join(argv))
        for _, stage in markers:
            on_stage(stage)
        return

    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cfg.repo_dir,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=env,
    )
    stage = start_stage
    tail: list[str] = []
    assert proc.stdout is not None
    async for raw in proc.stdout:
        line = raw.decode(errors="replace").rstrip()
        tail.append(line)
        del tail[:-60]
        log.info("[%s] %s", argv[-2] if len(argv) >= 2 else "?", line)
        for marker, marked_stage in markers:
            if marker in line:
                if marked_stage != stage:
                    stage = marked_stage
                    on_stage(stage)
                break
    await proc.wait()
    if proc.returncode != 0:
        raise ProvisionError(stage, "\n".join(tail))


async def ghcr_login(cfg: Config) -> None:
    """docker login so provision/deploy can pull. Idempotent; token via stdin only."""
    if cfg.dry_run:
        return
    proc = await asyncio.create_subprocess_exec(
        "docker", "login", "ghcr.io", "-u", cfg.ghcr_user, "--password-stdin",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate(cfg.ghcr_token.encode())
    if proc.returncode != 0:
        raise ProvisionError("deploy", f"ghcr login failed: {err.decode()[-300:]}")


async def provision(cfg: Config, org: str, image: str,
                    on_stage: Callable[[str], None]) -> None:
    await ghcr_login(cfg)
    await _run_script(
        cfg, ["bash", str(cfg.repo_dir / "bin" / "provision.sh"), org, image],
        on_stage, start_stage="db",
    )


async def deploy(cfg: Config, org: str, image: str,
                 on_stage: Callable[[str], None]) -> None:
    """Rolling (re)deploy of an existing org — the `upgrade`/`redeploy` path."""
    await ghcr_login(cfg)
    await _run_script(
        cfg, ["bash", str(cfg.repo_dir / "bin" / "deploy.sh"), org, image],
        on_stage, start_stage="deploy",
    )


async def deprovision(cfg: Config, org: str,
                      on_stage: Callable[[str], None]) -> None:
    """Tear down an org: stack, secrets/configs, database + role. No ghcr_login —
    nothing is pulled. Git removal is the delete flow's job, not the script's."""
    await _run_script(
        cfg, ["bash", str(cfg.repo_dir / "bin" / "deprovision.sh"), org],
        on_stage, start_stage="stack", markers=_DEPROVISION_MARKERS,
    )
