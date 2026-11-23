"""The offboarding state machine: delete <org> → typed confirm → full teardown.

delete <org>:          validate → red warning card (NO buttons) + arm a 5-min window.
delete <org> confirm:  consume the armed request → deprovision.sh with live progress
                       (stack, secrets, database) → git rm orgs/<org> + push (audit
                       trail) → offboarded card with external-cleanup reminders.

Confirmation is typed, not tapped: the operator writes the slug twice, so a stray card
tap can never destroy an org. Only the failure card's Retry button uses the standard
pending-token tap — by then the destruction was already authorized and partially done,
and deprovision.sh is idempotent, so resume should be low-friction.
"""
from __future__ import annotations

import asyncio
import logging
import shutil

from . import cards, gitops, images, orggen, provisioner
from .config import Config
from .deploy_flow import Channel
from .metrics import MetricsStore, OpRecord, OpTimer
from .state import PendingAction, RunState

log = logging.getLogger("fleetbot.delete")


class DeleteFlow:
    def __init__(self, cfg: Config, channel: Channel, state: RunState,
                 metrics: MetricsStore) -> None:
        self.cfg = cfg
        self.channel = channel
        self.state = state
        self.metrics = metrics

    # ------------------------------------------------------------ command entry

    async def request(self, *, chat_id: str, requester: str, org: str) -> None:
        """Validate, arm the delete, post the warning card. Nothing is mutated."""
        await gitops.refresh(self.cfg)
        # Not orggen.validate_slug — that rejects EXISTING orgs (onboarding direction).
        if not orggen.SLUG_RE.fullmatch(org) or org in orggen.RESERVED:
            await self.channel.send(chat_id, f"❌ `{org}` is not a valid org slug")
            return
        in_git = org in gitops.list_orgs(self.cfg.repo_dir)
        has_stack = await images.current_image(org) is not None
        if not in_git and not has_stack:
            await self.channel.send(
                chat_id, f"❌ nothing to delete — no orgs/{org} and no `{org}_core` "
                         f"service. Orphaned DB/secrets? Run `bin/deprovision.sh {org}` "
                         f"by hand.")
            return
        if self.state.is_busy(org):
            await self.channel.send(chat_id, f"❌ a flow for `{org}` is already in flight")
            return

        self.state.arm_delete(org, PendingAction(
            kind="delete", params={"org": org, "chat_id": chat_id},
            requester_id=requester,
        ))
        footprint = [
            f"- swarm stack `{org}` (service `{org}_core`)"
            + ("" if has_stack else " — *already gone*"),
            f"- all `{org}_*` docker secrets + entry configs",
            f"- database `hl_{org}` + role `{org}` — **all conversations, memory, "
            f"users, billing**",
            f"- `orgs/{org}/` in git" + ("" if in_git else " — *already gone*"),
        ]
        await self.channel.send_card(chat_id, cards.delete_warning(
            org=org, footprint_md="\n".join(footprint)))

    async def confirm(self, *, chat_id: str, requester: str, org: str) -> None:
        """The typed second step. Consumes the armed request (single-use, 5-min TTL)."""
        action = self.state.take_armed_delete(org)
        if action is None:
            await self.channel.send(
                chat_id, f"❌ nothing armed for `{org}` (or it expired) — "
                         f"run `delete {org}` first")
            return
        if self.state.is_busy(org):
            await self.channel.send(chat_id, f"❌ a flow for `{org}` is already in flight")
            return
        action.confirmed_by = requester  # the audit trail names both operators
        action.requester_id = action.requester_id or requester
        action.params["chat_id"] = chat_id
        await self.execute(action)

    # ------------------------------------------------------------ confirm entry

    async def execute(self, action: PendingAction) -> None:
        """Runs after a typed confirm OR a failure-card Retry tap. Owns busy_orgs."""
        org = action.params["org"]
        self.state.busy_orgs.add(org)
        try:
            await self._execute(action)
        finally:
            self.state.busy_orgs.discard(org)

    async def _execute(self, action: PendingAction) -> None:
        org, chat_id = action.params["org"], action.params["chat_id"]
        title = f"Offboarding {org}"
        progress_id = await self.channel.send_card(chat_id, cards.progress(
            title=title, done=["queued"], current="stack",
            stages=cards.DELETE_STAGES))

        record = await self._run(progress_id, title, org, chat_id,
                                 requester=action.requester_id)
        if record is None:
            return

        # Git removal LAST: until the runtime teardown actually succeeded, the org
        # keeps existing in git, so a mid-failure state is honestly represented and
        # Retry (script re-run = fast no-ops) can finish the job including this step.
        if progress_id:
            await self.channel.update_card(progress_id, cards.progress(
                title=title, done=["queued", "stack", "secrets", "db"],
                current="git", stages=cards.DELETE_STAGES))
        await gitops.refresh(self.cfg)
        org_dir = self.cfg.repo_dir / "orgs" / org
        sha = "nothing to commit"
        if org_dir.exists():
            if self.cfg.dry_run:
                sha = "dry-run"
            else:
                shutil.rmtree(org_dir)
                sha = await gitops.commit_and_push(
                    self.cfg, paths=[f"orgs/{org}"],
                    message=f"[skip ci] offboard {org} via fleet bot "
                            f"(requested by {action.audit})")

        if progress_id:
            await self.channel.update_card(progress_id, cards.progress(
                title=title, done=[k for k, _ in cards.DELETE_STAGES], current=None,
                stages=cards.DELETE_STAGES, note="all stages complete"))
        await self.channel.send_card(chat_id, cards.offboarded(
            org=org,
            removed=[f"stack `{org}`", f"`{org}_*` secrets + configs",
                     f"database `hl_{org}` + role", f"`orgs/{org}` (commit `{sha}`)"],
            sha=sha, duration_s=record.duration_s))

    async def _run(self, progress_id: str | None, title: str, org: str,
                   chat_id: str, *, requester: str = "") -> OpRecord | None:
        """deprovision.sh with live card updates + timing. Returns the recorded OpRecord
        on success, None on failure. Mirrors deploy_flow._run, minus the image plumbing."""
        done: list[str] = ["queued"]
        current: list[str | None] = [None]
        timer = OpTimer(kind="delete", org=org, requester=requester)

        def on_stage(stage: str) -> None:
            if current[0]:
                done.append(current[0])
            current[0] = stage
            timer.mark(stage)
            if progress_id:
                asyncio.get_running_loop().create_task(
                    self.channel.update_card(progress_id, cards.progress(
                        title=title, done=done, current=stage,
                        stages=cards.DELETE_STAGES)))

        try:
            async with self.state.exec_lock:
                await provisioner.deprovision(self.cfg, org, on_stage)
        except provisioner.ProvisionError as exc:
            self.metrics.record(timer.done(ok=False, error=f"failed at {exc.stage}"))
            retry_token = self.state.add_pending(PendingAction(
                kind="delete", params={"org": org, "chat_id": chat_id},
                requester_id="",  # whoever taps Retry is re-authorized at tap time
            ))
            failure_card = cards.failure(title=title, stage=exc.stage,
                                         log_tail=exc.log_tail, token=retry_token)
            if progress_id:
                await self.channel.update_card(progress_id, failure_card)
            else:
                await self.channel.send_card(chat_id, failure_card)
            return None
        record = timer.done(ok=True)
        self.metrics.record(record)
        return record
