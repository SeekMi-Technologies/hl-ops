"""Schema operations: survey, rehearse, backup, restore.

The database half of fleet ops, which until now had no bot surface at all — the only
thing that ever touched an org's schema was a deploy, and the only report was whether it
crashed. Four commands, in the order an operator actually needs them:

    schema [org|all]     read-only sweep: what would migrate, what needs downtime, and
                         which stores are AHEAD of the baseline (#557) or still on a
                         boot-DDL image that rewrites schema on restart
    rehearse <org>       migrate a COPY and diff it against a clean database — the only
                         check that catches a migration which SUCCEEDS onto a wrong shape
    backup <org>         a dump on demand (deploys take their own before migrating)
    restore <org> <id>   reload from a dump. Destructive, typed confirm, never automatic

WHY RESTORE IS NOT A BUTTON. Every other flow here confirms by tapping a card. This one
makes the operator type the slug, the same ceremony `delete` uses, because a restore is
not an undo: it is a jump back to the moment the dump was taken, and everything the org
did since then stops existing. A stray tap must not be able to do that.
"""
from __future__ import annotations

import logging
import time
from pathlib import Path

from . import cards, gitops, images, orggen, provisioner
from .config import Config
from .deploy_flow import Channel
from .metrics import MetricsStore, OpTimer
from .state import PendingAction, RunState

log = logging.getLogger("fleetbot.schema")

# The same directory provisioner passes to every script it runs, so what the bot lists can
# never drift from what db-backup.sh wrote.
BACKUP_DIR = Path(provisioner.BACKUP_DIR)


def _age(seconds: float) -> str:
    if seconds < 3600:
        return f"{int(seconds // 60)}m ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h ago"
    return f"{int(seconds // 86400)}d ago"


def _human_size(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.0f}{unit}"
        n /= 1024.0
    return f"{n:.0f}B"


def list_dumps(org: str) -> list[Path]:
    """Newest first. Missing directory is not an error — it just means no dumps yet."""
    org_dir = BACKUP_DIR / org
    if not org_dir.is_dir():
        return []
    return sorted(org_dir.glob("*.dump"), key=lambda p: p.stat().st_mtime, reverse=True)


class SchemaFlow:
    def __init__(self, cfg: Config, channel: Channel, state: RunState,
                 metrics: MetricsStore) -> None:
        self.cfg = cfg
        self.channel = channel
        self.state = state
        self.metrics = metrics

    def _known(self, org: str) -> bool:
        return org in gitops.list_orgs(self.cfg.repo_dir)

    # ------------------------------------------------------------------- survey

    async def survey(self, *, chat_id: str, target: str) -> None:
        await gitops.refresh(self.cfg)
        if target != "all" and not self._known(target):
            await self.channel.send(chat_id, f"❌ unknown org `{target}`")
            return
        # Survey WITH the newest main image, not with whatever each org happens to run:
        # `db-check` and `db-plan` live in the image, so an org on an older tag cannot
        # answer for itself — and the survey's whole job is to be run before that tag is
        # rolled anywhere. Read-only one-shots; nothing is deployed.
        try:
            probe = await images.latest_main_tag(self.cfg)
        except images.ImageError as exc:
            log.warning("no candidate image to survey with (%s)", exc)
            probe = ""
        await self.channel.send(
            chat_id, f"reading schema state for {target}"
                     + (f" as of `{probe.split(':')[-1]}`…" if probe else "…"))
        try:
            table = await provisioner.survey(self.cfg, target, probe)
        except provisioner.ProvisionError as exc:
            await self.channel.send(chat_id, f"❌ survey failed:\n```\n{exc.log_tail[-800:]}\n```")
            return
        await self.channel.send_card(chat_id, cards.db_survey(target=target, table=table))

    # ----------------------------------------------------------------- rehearse

    async def rehearse(self, *, chat_id: str, requester: str, org: str,
                       image: str = "") -> None:
        """Migrate a copy and diff it. Touches no live data, so no confirm card — but it
        creates scratch databases, so it stays in the peer-visible ops chat."""
        await gitops.refresh(self.cfg)
        if not self._known(org):
            await self.channel.send(chat_id, f"❌ unknown org `{org}`")
            return
        if self.state.is_busy(org):
            await self.channel.send(chat_id, f"❌ a flow for `{org}` is already in flight")
            return
        if not image:
            try:
                image = await images.latest_main_tag(self.cfg)
            except images.ImageError as exc:
                await self.channel.send(chat_id, f"❌ {exc}")
                return

        self.state.busy_orgs.add(org)
        timer = OpTimer(kind="rehearse", org=org, image=image, requester=requester)
        stages: list[str] = []
        progress_id = await self.channel.send_card(chat_id, cards.progress(
            title=f"Rehearsing {org} → {image.split(':')[-1]}",
            done=[], current="backup", note="migrating a copy, not the live store",
            stages=cards.REHEARSE_STAGES))

        def on_stage(stage: str) -> None:
            timer.mark(stage)
            stages.append(stage)

        try:
            out = await provisioner.rehearse(self.cfg, org, image, on_stage)
            verdict = "clean"
        except provisioner.ProvisionError as exc:
            # db-rehearse.sh exits non-zero for BOTH "the shapes differ" (the finding it
            # exists to produce) and "the rehearsal broke". Telling them apart matters: a
            # difference is a fact about the org, a breakage is a fact about the rehearsal
            # and says nothing about the org at all. The script announces the former.
            out = exc.log_tail
            verdict = "differs" if "DIFFERENT" in out else "failed"
        finally:
            self.state.busy_orgs.discard(org)
        self.metrics.record(timer.done(
            ok=verdict == "clean",
            error={"clean": "", "differs": "shape differs",
                   "failed": "rehearsal did not finish"}[verdict]))
        if progress_id:
            await self.channel.update_card(progress_id, cards.progress(
                title=f"Rehearsed {org}", done=stages, current=None,
                stages=cards.REHEARSE_STAGES))
        await self.channel.send_card(chat_id, cards.rehearsal(
            org=org, image=image, verdict=verdict, body=out))

    # ------------------------------------------------------------------- backup

    async def backup(self, *, chat_id: str, requester: str, org: str) -> None:
        await gitops.refresh(self.cfg)
        if not self._known(org):
            await self.channel.send(chat_id, f"❌ unknown org `{org}`")
            return
        timer = OpTimer(kind="backup", org=org, requester=requester)
        await self.channel.send(chat_id, f"backing up `{org}`…")
        try:
            out = await provisioner.backup(self.cfg, org, timer.mark)
        except provisioner.ProvisionError as exc:
            self.metrics.record(timer.done(ok=False, error=f"failed at {exc.stage}"))
            await self.channel.send(chat_id, f"❌ backup failed:\n```\n{exc.log_tail[-800:]}\n```")
            return
        self.metrics.record(timer.done(ok=True))
        line = next((ln for ln in out.splitlines() if ln.startswith("backed up ")), out[-200:])
        await self.channel.send(chat_id, f"✅ {line}")

    async def list_backups(self, *, chat_id: str, org: str) -> None:
        await gitops.refresh(self.cfg)
        if not self._known(org):
            await self.channel.send(chat_id, f"❌ unknown org `{org}`")
            return
        now = time.time()
        rows = [
            (p.name, _age(now - p.stat().st_mtime), _human_size(p.stat().st_size))
            for p in list_dumps(org)
        ]
        await self.channel.send_card(chat_id, cards.backups(org=org, rows=rows))

    # ------------------------------------------------------------------ restore

    async def request_restore(self, *, chat_id: str, requester: str, org: str,
                              dump_id: str) -> None:
        """Validate, arm, warn. Nothing is mutated — the confirm is typed, not tapped."""
        await gitops.refresh(self.cfg)
        if not orggen.SLUG_RE.fullmatch(org) or not self._known(org):
            await self.channel.send(chat_id, f"❌ unknown org `{org}`")
            return
        match = next((p for p in list_dumps(org) if p.name == dump_id), None)
        if match is None:
            available = ", ".join(f"`{p.name}`" for p in list_dumps(org)[:5]) or "(none)"
            await self.channel.send(
                chat_id, f"❌ no dump `{dump_id}` for `{org}`. Available: {available}")
            return
        if self.state.is_busy(org):
            await self.channel.send(chat_id, f"❌ a flow for `{org}` is already in flight")
            return

        stat = match.stat()
        self.state.arm("restore", org, PendingAction(
            kind="restore",
            params={"org": org, "dump": str(match), "chat_id": chat_id},
            requester_id=requester,
        ))
        await self.channel.send_card(chat_id, cards.restore_warning(
            org=org, dump=str(match),
            taken_at=time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(stat.st_mtime)),
            size=_human_size(stat.st_size),
        ))

    async def confirm_restore(self, *, chat_id: str, org: str, dump_id: str,
                              requester: str = "") -> None:
        action = self.state.take_armed("restore", org)
        if action is None:
            await self.channel.send(
                chat_id, f"❌ no armed restore for `{org}` (expired, or never armed). "
                         f"Run `restore {org} {dump_id}` first.")
            return
        if Path(action.params["dump"]).name != dump_id:
            await self.channel.send(
                chat_id, f"❌ armed dump is `{Path(action.params['dump']).name}`, not "
                         f"`{dump_id}` — re-arm with the one you mean.")
            return

        org = action.params["org"]
        dump = action.params["dump"]
        action.confirmed_by = requester
        log.info("restore %s from %s: requested by %s", org, Path(dump).name, action.audit)
        self.state.busy_orgs.add(org)
        timer = OpTimer(kind="restore", org=org, requester=action.requester_id)
        stages: list[str] = []
        progress_id = await self.channel.send_card(chat_id, cards.progress(
            title=f"Restoring {org}", done=[], current="quiesce",
            note=f"from {Path(dump).name}", stages=cards.RESTORE_STAGES))

        def on_stage(stage: str) -> None:
            timer.mark(stage)
            stages.append(stage)

        try:
            async with self.state.exec_lock:
                await provisioner.restore(self.cfg, org, dump, on_stage)
        except provisioner.ProvisionError as exc:
            self.metrics.record(timer.done(ok=False, error=f"failed at {exc.stage}"))
            await self.channel.send_card(chat_id, cards.failure(
                title=f"Restore of {org} failed", stage=exc.stage,
                log_tail=exc.log_tail, token=None))
            return
        finally:
            self.state.busy_orgs.discard(org)
        rec = timer.done(ok=True)
        self.metrics.record(rec)
        if progress_id:
            await self.channel.update_card(progress_id, cards.progress(
                title=f"Restored {org}", done=stages, current=None,
                note=f"from {Path(dump).name} · {rec.duration_s:g}s",
                stages=cards.RESTORE_STAGES))
        await self.channel.send(
            chat_id,
            f"✅ `{org}` restored from `{Path(dump).name}`. Everything written after that "
            f"dump is gone — check the org before telling anyone it is fine.")
