"""Run bin/provision.sh / bin/deploy.sh as subprocesses, streaming stage progress.

The bot container has the docker socket, the age key, and PG admin creds — the same
powers an operator shell on the manager has, exercised through the same scripts. Stage
markers are parsed from the scripts' existing stdout lines (no script changes needed):

    "ensuring role + database"  → db
    "  secret " / "rotated"     → secrets      (secrets.sh output)
    "blob store for "           → blob         (bin/blobstore.py ensure, via bin/_blob.sh)
    "init schema in"            → schema
    "planning "                 → plan         (deploy.sh: what will this migration do?)
    "quiescing "                → quiesce      (deploy.sh: a downtime release)
    "backing up "               → backup       (db-backup.sh)
    "migrating "                → migrate      (deploy.sh, printed since it was written —
                                                it just never had a stage of its own)
    "deploying "                → deploy       (deploy.sh)
    "smoke: "                   → smoke
    "bootstrapping admin"       → admin

A deploy carrying a schema-breaking migration spends 2-4 minutes between `quiesce` and
`deploy` with the org intentionally at zero replicas. Those stages exist so the progress
card can say which of those minutes it is in; a single ⏳ for the whole window is how an
operator ends up pressing things.
"""
from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable

from .config import Config

log = logging.getLogger("fleetbot.provision")

# Where db-backup.sh writes and the bot reads. ONE definition, passed into every script
# below, because the two sides have to agree: `/opt/hl-fleet` is a host bind mounted at the
# SAME path inside and outside this container (bot/stack.yml), which is what lets
# `docker run -v` write a dump the bot can then list and prune.
BACKUP_DIR = os.environ.get("FLEETBOT_BACKUP_DIR", "/opt/hl-fleet/backups")

_MARKERS: list[tuple[str, str]] = [
    ("ensuring role + database", "db"),
    ("ensuring pgvector extension", "db"),
    ("blob store for ", "blob"),
    ("secret ", "secrets"),
    ("rotated ", "secrets"),
    ("kept ", "secrets"),
    ("init schema in", "schema"),
    ("planning ", "plan"),
    ("quiescing ", "quiesce"),
    ("backing up ", "backup"),
    ("migrating ", "migrate"),
    ("deploying ", "deploy"),
    ("smoke: ", "smoke"),
    ("bootstrapping admin", "admin"),
]

# db-backup.sh on its own (the `backup <org>` command).
_BACKUP_MARKERS: list[tuple[str, str]] = [
    ("backing up ", "backup"),
    ("backed up ", "verify"),
    ("pruning ", "prune"),
]

# db-restore.sh. "deploying " is the scale-back-up at the end, deliberately sharing the
# deploy stage name so a restore reads like every other flow that ends with the org up.
_RESTORE_MARKERS: list[tuple[str, str]] = [
    ("quiescing ", "quiesce"),
    ("database ", "db"),
    ("restoring ", "restore"),
    ("deploying ", "deploy"),
]

# db-rehearse.sh — a dry run against a copy, so its stages name the comparison, not a roll.
_REHEARSE_MARKERS: list[tuple[str, str]] = [
    ("backing up ", "backup"),
    ("cloning into ", "clone"),
    ("--- db-check", "check"),
    ("--- db-upgrade", "migrate"),
    ("building a virgin", "compare"),
    ("--- shape diff", "compare"),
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
    extra_env: dict[str, str] | None = None,
) -> str:
    env = {
        **{k: v for k, v in os.environ.items() if k in ("PATH", "HOME")},
        "SOPS_AGE_KEY": cfg.age_key,
        "PG_ADMIN_URL": cfg.pg_admin_url,
        "PG_HOST": cfg.pg_host,
        "PG_PORT": cfg.pg_port,
        "BACKUP_DIR": BACKUP_DIR,
        # bin/blobstore.py's credentials (provision/deprovision); empty ⇒ skipped there.
        **cfg.contabo_env,
        **(extra_env or {}),
    }
    if cfg.dry_run:
        log.info("DRY RUN — would exec: %s", " ".join(argv))
        for _, stage in markers:
            on_stage(stage)
        return ""

    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cfg.repo_dir,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=env,
    )
    stage = start_stage
    out: list[str] = []
    assert proc.stdout is not None
    async for raw in proc.stdout:
        line = raw.decode(errors="replace").rstrip()
        out.append(line)
        log.info("[%s] %s", argv[-2] if len(argv) >= 2 else "?", line)
        for marker, marked_stage in markers:
            if marker in line:
                if marked_stage != stage:
                    stage = marked_stage
                    on_stage(stage)
                break
    await proc.wait()
    if proc.returncode != 0:
        # The tail, not the whole run: a failure card has to stay readable in a chat.
        raise ProvisionError(stage, "\n".join(out[-60:]))
    return "\n".join(out)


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
        extra_env=_node_ssh_env(cfg),
    )


def _node_ssh_env(cfg: Config) -> dict[str, str]:
    """bin/slack-release.sh runs `hl slack-uninstall` in a worker's core over the same
    node ssh the live stats use; without these it would guess the user and miss the key."""
    env = {"FLEETBOT_NODE_SSH_USER": cfg.node_ssh_user,
           "FLEETBOT_NODE_KNOWN_HOSTS": str(cfg.node_known_hosts_path)}
    if cfg.node_ssh_key_path is not None:
        env["HL_NODE_SSH_KEY"] = str(cfg.node_ssh_key_path)
    return env


async def backup(cfg: Config, org: str, on_stage: Callable[[str], None]) -> str:
    """Dump one org's database on demand.

    Logs in first: the dump itself runs a Postgres image, but working out WHERE to dump
    means rendering the org's spec, and that runs the org's own (private) image."""
    await ghcr_login(cfg)
    return await _run_script(
        cfg, ["bash", str(cfg.repo_dir / "bin" / "db-backup.sh"), org],
        on_stage, start_stage="backup", markers=_BACKUP_MARKERS,
    )


async def restore(cfg: Config, org: str, dump: str,
                  on_stage: Callable[[str], None]) -> str:
    """Reload one org's database from a dump. DESTRUCTIVE — every write since the dump
    is discarded, which is why the flow above this makes the operator type the slug.

    `--yes` because the typed confirmation already happened in the ops chat; the script's
    own prompt has no terminal to read from here."""
    await ghcr_login(cfg)
    return await _run_script(
        cfg, ["bash", str(cfg.repo_dir / "bin" / "db-restore.sh"), org, dump, "--yes"],
        on_stage, start_stage="quiesce", markers=_RESTORE_MARKERS,
    )


async def rehearse(cfg: Config, org: str, image: str,
                   on_stage: Callable[[str], None]) -> str:
    """Migrate a COPY of one org's database and diff it against a clean one.

    Pulls, because the rehearsal is only meaningful for the image about to be deployed."""
    await ghcr_login(cfg)
    argv = ["bash", str(cfg.repo_dir / "bin" / "db-rehearse.sh"), org]
    if image:
        argv.append(image)
    return await _run_script(
        cfg, argv, on_stage, start_stage="backup", markers=_REHEARSE_MARKERS,
    )


async def survey(cfg: Config, target: str, probe_image: str = "") -> str:
    """The fleet's schema state as a table. Read-only, so no stages worth reporting.

    `probe_image` is the image the questions are asked BY — without it, orgs on tags that
    predate `db-check` cannot answer, which is every org until the release this exists to
    gate has already shipped."""
    await ghcr_login(cfg)
    argv = ["bash", str(cfg.repo_dir / "bin" / "db-survey.sh"), target]
    if probe_image:
        argv.append(probe_image)
    return await _run_script(
        cfg, argv, lambda _stage: None, start_stage="survey", markers=[],
    )


async def inspect_org(cfg: Config, org: str, image: str = "") -> dict[str, str]:
    """One org's schema state as KEY=VALUE, straight from bin/db-inspect.sh.

    What the upgrade card calls before it asks anyone to confirm: an operator tapping
    Confirm on "rolls start-first, swarm rolls back if it fails" deserves to know when
    that sentence is false for the release in front of them.

    Never raises: an org that cannot be inspected must degrade the card to "unknown",
    not take down the whole plan."""
    if cfg.dry_run:
        # Canned like the other _fake_* rehearsal paths: a downtime release, so the card
        # under test is the one that actually needed writing.
        return {"image": image or "hidden-layer:main-dryrun", "era": "current",
                "applied": "adb1eb78fb58", "pending": "8", "downtime": "1",
                "head": "c8c039912f27", "ahead": ""}
    # ("", image): let db-inspect resolve what the org is RUNNING (that is what decides
    # `era`) and ask the CANDIDATE image the questions about what deploying it would do.
    # Passing the candidate as the running image would report every org as up-to-date.
    argv = ["bash", str(cfg.repo_dir / "bin" / "db-inspect.sh"), org, "", image]
    try:
        await ghcr_login(cfg)
        out = await _run_script(cfg, argv, lambda _stage: None,
                                start_stage="inspect", markers=[])
    except ProvisionError as exc:
        log.warning("db-inspect %s failed: %s", org, exc.log_tail[-200:])
        return {"era": "unreadable"}
    fields: dict[str, str] = {}
    for line in out.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip().isidentifier():
            fields[key.strip()] = value.strip()
    return fields or {"era": "unreadable"}
