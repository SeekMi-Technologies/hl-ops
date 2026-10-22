"""upgrade <org> | upgrade all — roll orgs onto the newest shared main-<sha> image.

Fleet policy: main pushes only BUILD the image; applying it is this deliberate action.
`upgrade all` walks every org whose config.toml has image_channel = "main" (the default),
sequentially, each gated by deploy.sh's own /readyz smoke; it stops at the first failure
(nothing is left half-rolled except the one org, which gets a Retry card).

"the swarm keeps that org's old task" is now true, and used not to be: the core is rendered
with update_config.order=start-first and failure_action=rollback plus a /readyz healthcheck
(bin/render.py), so the old task serves until the new one is healthy and swarm reverts on its
own if it never gets there. Before that the rendered stack carried no update_config and no
healthcheck at all, so swarm ran its defaults — stop-first, failure_action=pause — and a bad
image took the org down and left it down.

Each org's deploy also migrates its database first (deploy.sh runs `hl db-upgrade` before the
roll), so a failure can be the schema rather than the image; the card links the deploy log.

WHICH IS WHY THE CONFIRM CARD ASKS THE DATABASE FIRST. The paragraph above — old task
kept, swarm reverts on its own — is true for an ordinary release and FALSE for one
carrying a migration the old code cannot survive: reverting would put the previous image
in front of a schema that has already moved past it, so deploy.sh disables rollback,
quiesces the org, and takes a dump instead. An operator tapping Confirm is choosing
between those two very different things, so the card runs `db-inspect` per org and says
which one this is, with the downtime, before anyone taps anything.

And `upgrade all` refuses outright when the plan contains such a release: fourteen orgs
taken down in sequence by one tap is not a fleet operation, it is an incident. One org at
a time, rehearsed first (`rehearse <org>`), is the documented rollout — `upgrade all
anyway` exists for the operator who has read that and means it.
"""
from __future__ import annotations

import asyncio
import logging
import re

from . import cards, gitops, images, provisioner
from .config import Config
from .deploy_flow import Channel
from .metrics import MetricsStore, OpTimer
from .state import PendingAction, RunState

log = logging.getLogger("fleetbot.upgrade")


class UpgradeFlow:
    def __init__(self, cfg: Config, channel: Channel, state: RunState,
                 metrics: MetricsStore) -> None:
        self.cfg = cfg
        self.channel = channel
        self.state = state
        self.metrics = metrics

    async def request(self, *, chat_id: str, requester: str, target: str,
                      force: bool = False) -> None:
        """target = an org slug or "all". Posts the confirm card with a current→new diff.

        `force` is `upgrade all anyway`: proceed even though the plan contains a release
        that needs downtime."""
        await gitops.refresh(self.cfg)
        try:
            image = await images.latest_main_tag(self.cfg)
            await images.verify_pullable(self.cfg, image)
        except images.ImageError as exc:
            await self.channel.send(chat_id, f"❌ {exc}")
            return

        if target == "all":
            orgs = [o for o in gitops.list_orgs(self.cfg.repo_dir)
                    if gitops.image_channel(self.cfg.repo_dir, o) == "main"]
            skipped = [o for o in gitops.list_orgs(self.cfg.repo_dir) if o not in orgs]
        else:
            if target not in gitops.list_orgs(self.cfg.repo_dir):
                await self.channel.send(chat_id, f"❌ unknown org `{target}`")
                return
            orgs, skipped = [target], []

        lines = []
        plan: list[str] = []
        for org in orgs:
            current = await images.current_image(org)
            if current is None:
                lines.append(f"▫️ `{org}` — not provisioned, skipping")
            elif current == image:
                lines.append(f"✅ `{org}` — already on `{image.split(':')[-1]}`")
            else:
                plan.append(org)
                lines.append(
                    f"⬆️ `{org}` — `{current.split(':')[-1]}` → `{image.split(':')[-1]}`")
        for org in skipped:
            lines.append(f"⏭️ `{org}` — image_channel = \"org\" (custom code), skipped")

        if not plan:
            await self.channel.send(
                chat_id, "Nothing to upgrade:\n" + "\n".join(lines))
            return

        # WHAT WILL THIS DO TO EACH DATABASE? Asked against the NEW image, concurrently
        # because a fleet-wide plan is fifteen container starts and nobody should wait for
        # them in series. Never fatal: an org that cannot be inspected is reported as
        # unknown rather than blocking the whole card.
        schema = dict(zip(plan, await asyncio.gather(
            *(provisioner.inspect_org(self.cfg, org, image) for org in plan)),
            strict=True))
        downtime_orgs = [o for o in plan if schema[o].get("downtime") == "1"]
        # BLOCKED, not merely annotated: a store ahead of the baseline migrates green onto
        # a shape nobody designed, and a pre-cutover image rewrites schema on its next
        # restart. Both are decisions, not deploys. An org that merely could not be
        # INSPECTED is a warning — deploy.sh re-plans and re-checks per org anyway, so a
        # flaky read must not be able to block the fleet.
        blocked = [o for o in plan
                   if schema[o].get("ahead") or schema[o].get("era") == "boot-ddl"]
        notes: dict[str, list[str]] = {}
        for org in plan:
            info = schema[org]
            pending = info.get("pending", "?")
            if info.get("ahead"):
                notes[org] = [f"    🛑 schema is AHEAD of the baseline (carries "
                              f"{info['ahead']}) — this org must be stamped or converged, "
                              f"not deployed over"]
            elif info.get("era") == "boot-ddl":
                notes[org] = ["    🛑 pre-cutover image — its boot still writes schema; "
                              "upgrading it is what fixes that, but do it before any "
                              "renaming release"]
            elif info.get("era") in ("unreadable", "unprovisioned"):
                notes[org] = ["    ⚠️ could not read this org's schema state — deploy.sh "
                              "will re-check before it migrates"]
            elif info.get("downtime") == "1":
                notes[org] = [f"    ⚠️ schema: {pending} pending · **DOWNTIME ~2-4 min** · "
                              f"the old image cannot run against it, and there is no "
                              f"downgrade"]
            elif pending not in ("0", "?"):
                notes[org] = [f"    schema: {pending} pending · rolling, no downtime"]
        annotated = []
        for line in lines:
            annotated.append(line)
            org = line.split("`")[1] if "`" in line else ""
            annotated.extend(notes.get(org, []) if org in plan else [])
        lines = annotated

        if downtime_orgs and target == "all" and not force:
            # The rollout rule, enforced rather than written down: one org at a time,
            # rehearsed first. Fourteen sequential outages behind one tap is not an
            # operation anyone intends.
            await self.channel.send(chat_id, "\n".join([
                "🛑 **Not doing `upgrade all` for this release.**", "",
                f"It carries a migration that needs downtime for: "
                f"{', '.join(f'`{o}`' for o in downtime_orgs)}.",
                "The old image cannot run against the new schema and the migration has no "
                "downgrade, so each of those orgs goes down for 2-4 minutes and cannot be "
                "rolled back — only forward, or restored from the dump the deploy takes.",
                "", "Do it one org at a time, smallest first:",
                f"  `rehearse {downtime_orgs[0]}` — migrate a copy, read the shape diff",
                f"  `upgrade {downtime_orgs[0]}` — then watch it before the next",
                "", "`upgrade all anyway` overrides this if you have read the above.",
            ]))
            return
        if blocked:
            detail = []
            for org in blocked:
                detail.append(f"`{org}`")
                detail.extend(notes.get(org, []))
            await self.channel.send(chat_id, "\n".join(
                ["🛑 **Some orgs are not in a state to be upgraded:**", ""] + detail
                + ["", "Fix or decide on those first — `schema all` shows the fleet."]))
            return
        busy = [o for o in plan if self.state.is_busy(o)]
        if busy:
            await self.channel.send(
                chat_id, f"❌ flows already in flight for: {', '.join(busy)}")
            return

        for org in plan:
            self.state.busy_orgs.add(org)
        token = self.state.add_pending(PendingAction(
            kind="upgrade",
            params={"orgs": plan, "image": image, "chat_id": chat_id, "org": ",".join(plan)},
            requester_open_id=requester,
            holds_busy=True,
        ))
        if downtime_orgs:
            footer = (
                "\n\n**This is not a rolling update.** Each flagged org is scaled to ZERO, "
                "dumped, migrated, then brought back — 2-4 minutes down apiece. Swarm's "
                "auto-rollback is DISABLED for them on purpose: reverting would put the old "
                "image in front of a schema it cannot read. If one fails, the choices are "
                "roll forward or `restore` from the dump. Stops on first failure."
            )
        else:
            footer = ("\n\nEach org migrates, then rolls start-first; gated by its /readyz "
                      "smoke; stops on first failure (swarm rolls back to the old task).")
        await self.channel.send_card(chat_id, cards.confirm_action(
            title=f"Upgrade {len(plan)} org(s) → {image.split(':')[-1]}",
            body_md="\n".join(lines) + footer,
            token=token,
        ))

    async def execute(self, action: PendingAction) -> None:
        p = action.params
        orgs, image, chat_id = p["orgs"], p["image"], p["chat_id"]
        n = len(orgs)
        # One card, updated in place through the whole run — no per-org message spam.
        states: dict[str, str] = {org: "▫️" for org in orgs}
        # What the org is doing right now. A downtime release parks one org between
        # `quiesce` and `deploy` for minutes with the service deliberately at zero
        # replicas; a bare ⏳ for that window is indistinguishable from a wedged deploy.
        stages: dict[str, str] = {org: "" for org in orgs}

        def snapshot(note: str = "", done: bool = False) -> dict:
            return cards.upgrade_progress(
                image=image, states=[(o, states[o], stages[o]) for o in orgs],
                note=note, done=done)

        progress_id = await self.channel.send_card(chat_id, snapshot(note=f"0/{n} rolled"))
        try:
            total = 0.0
            for i, org in enumerate(orgs, 1):
                states[org] = "⏳"
                await self._update(progress_id, snapshot(note=f"rolling {org} ({i}/{n})"))
                timer = OpTimer(kind="upgrade", org=org, image=image,
                                requester=action.requester_open_id)

                # Both loop variables bound as defaults: the closure only outlives one
                # iteration by accident of scope, and an accident is not a thing to rely
                # on when the payload is which org's row moves on the card.
                def on_stage(stage: str, _org: str = org, _timer: OpTimer = timer) -> None:
                    _timer.mark(stage)
                    stages[_org] = stage

                try:
                    async with self.state.exec_lock:
                        await provisioner.deploy(self.cfg, org, image, on_stage)
                        stages[org] = ""
                except provisioner.ProvisionError as exc:
                    self.metrics.record(timer.done(ok=False, error=f"failed at {exc.stage}"))
                    states[org] = "❌"
                    remaining = orgs[i:]
                    for o in remaining:
                        states[o] = "⏸️"
                    note = (f"stopped at {org}" +
                            (f" · not rolled: {', '.join(remaining)}" if remaining else ""))
                    await self._update(progress_id, snapshot(note=note))
                    retry_token = self.state.add_pending(PendingAction(
                        kind="redeploy",
                        params={"org": org, "image": image, "chat_id": chat_id},
                        requester_open_id="",
                    ))
                    # The failure card stays a separate message — it carries the Retry
                    # button and the log tail, and is the one thing worth pinging on.
                    # deploy.sh prints the restore invocation when it fails AFTER the
                    # migration committed; lift it onto the card as the bot command, so
                    # nobody has to go hunting for a dump path under a failed deploy.
                    hint = ""
                    match = re.search(r"db-restore\.sh\s+\S+\s+(\S+)", exc.log_tail)
                    if match:
                        hint = f"restore {org} {match.group(1).rsplit('/', 1)[-1]}"
                    await self.channel.send_card(chat_id, cards.failure(
                        title=f"Upgrade stopped at {org} ({i}/{n})",
                        stage=exc.stage, log_tail=exc.log_tail, token=retry_token,
                        restore_hint=hint,
                    ))
                    return
                rec = timer.done(ok=True)
                self.metrics.record(rec)
                total += rec.duration_s
                states[org] = "✅"
                await self._update(progress_id, snapshot(note=f"{i}/{n} rolled · {total:g}s"))
            await self._update(progress_id, snapshot(
                note=f"{n} org(s) on {image.split(':')[-1]} · {total:g}s", done=True))
        finally:
            for org in orgs:
                self.state.busy_orgs.discard(org)

    async def _update(self, progress_id: str | None, card: dict) -> None:
        if progress_id:
            await self.channel.update_card(progress_id, card)
