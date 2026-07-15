"""Image tag resolution.

Default deploy/upgrade target = the newest `main-<sha>` tag in GHCR (built by the code
repo on every main push). Verified pullable with `docker manifest inspect` before any org
is touched. Also reads what an org currently runs (docker service inspect) for the
upgrade diff — the same "CURRENT" trick .github/workflows/deploy.yml uses.
"""
from __future__ import annotations

import asyncio
import json
import logging
import urllib.request

from .config import Config

log = logging.getLogger("fleetbot.images")


class ImageError(Exception):
    pass


def _ghcr_versions_sync(cfg: Config) -> list[dict]:
    owner, package = cfg.registry_package
    url = (f"https://api.github.com/orgs/{owner}/packages/container/"
           f"{package}/versions?per_page=100")
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {cfg.ghcr_token}",
        "Accept": "application/vnd.github+json",
    })
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.load(resp)


async def latest_main_tag(cfg: Config) -> str:
    """Newest main-<sha> image ref, e.g. ghcr.io/…/hidden-layer:main-ab12cd3."""
    versions = await asyncio.get_running_loop().run_in_executor(
        None, _ghcr_versions_sync, cfg
    )
    # Versions come newest-first; the first with a main-* tag wins.
    for v in versions:
        for tag in v.get("metadata", {}).get("container", {}).get("tags", []):
            if tag.startswith("main-"):
                return f"{cfg.registry}:{tag}"
    raise ImageError(
        "no main-<sha> image found in GHCR — push (or manually dispatch) a main build "
        "in the code repo first"
    )


async def verify_pullable(cfg: Config, image: str) -> None:
    """`docker manifest inspect` — fail fast before provision/upgrade touches anything.
    Logs into GHCR first: the fleet package is private, so an unauthenticated inspect
    would report every image as missing."""
    if cfg.dry_run:
        return
    from . import provisioner  # local import — provisioner imports nothing from us

    try:
        await provisioner.ghcr_login(cfg)
    except provisioner.ProvisionError as exc:
        raise ImageError(str(exc.log_tail)) from exc
    proc = await asyncio.create_subprocess_exec(
        "docker", "manifest", "inspect", image,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    if proc.returncode != 0:
        raise ImageError(f"image {image} not pullable: {err.decode(errors='replace')[-300:]}")


async def current_image(org: str) -> str | None:
    """What <org>_core runs now; None if the service doesn't exist (unprovisioned)."""
    proc = await asyncio.create_subprocess_exec(
        "docker", "service", "inspect", "--format",
        "{{ (index .Spec.TaskTemplate.ContainerSpec.Image) }}", f"{org}_core",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    if proc.returncode != 0:
        return None
    return out.decode().strip().split("@")[0] or None
