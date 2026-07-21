"""upgrade <org> | upgrade all — roll orgs onto the newest shared main-<sha> image.

Fleet policy: main pushes only BUILD the image; applying it is this deliberate action.
`upgrade all` walks every org whose config.toml has image_channel = "main" (the default),
sequentially, each gated by deploy.sh's own /healthz smoke; it stops at the first failure
(the swarm keeps that org's old task — nothing is left half-rolled except the one org,
which gets a Retry card).
"""
from __future__ import annotations

import logging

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

    async def request(self, *, chat_id: str, requester: str, target: str) -> None:
        """target = an org slug or "all". Posts the confirm card with a current→new diff."""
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
        busy = [o for o in plan if o in self.state.busy_orgs]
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
        ))
        await self.channel.send_card(chat_id, cards.confirm_action(
            title=f"Upgrade {len(plan)} org(s) → {image.split(':')[-1]}",
            body_md="\n".join(lines) + "\n\nSequential rolling deploys; each gated by its "
                    "/healthz smoke; stops on first failure (swarm keeps the old task).",
            token=token,
        ))

    async def execute(self, action: PendingAction) -> None:
        p = action.params
        orgs, image, chat_id = p["orgs"], p["image"], p["chat_id"]
        try:
            total = 0.0
            for i, org in enumerate(orgs, 1):
                await self.channel.send(
                    chat_id, f"⬆️ [{i}/{len(orgs)}] rolling `{org}` → `{image.split(':')[-1]}` …")
                timer = OpTimer(kind="upgrade", org=org, image=image,
                                requester=action.requester_open_id)
                try:
                    async with self.state.exec_lock:
                        await provisioner.deploy(self.cfg, org, image, timer.mark)
                except provisioner.ProvisionError as exc:
                    self.metrics.record(timer.done(ok=False, error=f"failed at {exc.stage}"))
                    retry_token = self.state.add_pending(PendingAction(
                        kind="redeploy",
                        params={"org": org, "image": image, "chat_id": chat_id},
                        requester_open_id="",
                    ))
                    await self.channel.send_card(chat_id, cards.failure(
                        title=f"Upgrade stopped at {org} ({i}/{len(orgs)})",
                        stage=exc.stage, log_tail=exc.log_tail, token=retry_token,
                    ))
                    remaining = orgs[i:]
                    if remaining:
                        await self.channel.send(
                            chat_id,
                            f"⏸️ not upgraded: {', '.join(remaining)} — fix `{org}` then "
                            f"`upgrade all` again (already-current orgs are skipped).")
                    return
                rec = timer.done(ok=True)
                self.metrics.record(rec)
                total += rec.duration_s
            await self.channel.send(
                chat_id, f"✅ upgrade complete — {len(orgs)} org(s) on "
                         f"`{image.split(':')[-1]}` in {total:g}s")
        finally:
            for org in orgs:
                self.state.busy_orgs.discard(org)
