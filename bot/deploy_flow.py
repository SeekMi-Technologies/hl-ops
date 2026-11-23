"""The onboarding state machine: deploy / retry / redeploy.

deploy <org>:  validate → confirm card → generate org files → commit+push (audit trail,
               BEFORE provisioning) → provision.sh with live progress card → verify
               /readyz → one-time password DM to the requester + success card.
retry <org>:   org dir exists but the org isn't healthy → re-run provision.sh (idempotent)
               → on success, re-DM the admin creds (the failed deploy never sent them).

Bootstrap credentials leave the bot one way only: Channel.send_private, a 1:1 DM to an
allowlisted operator. Never the ops channel, a thread, a log line or a slash response —
and if the DM cannot be delivered the ops channel is told so, with how to recover.
redeploy <org>: healthy org, rolling redeploy at its CURRENT image (config pickup).
"""
from __future__ import annotations

import asyncio
import logging

from . import cards, fleet_status, gitops, images, orggen, provisioner
from .config import Config
from .metrics import MetricsStore, OpRecord, OpTimer
from .state import PendingAction, RunState

log = logging.getLogger("fleetbot.deploy")


class Channel:
    """The minimal outbound surface flows need — implemented by app.FleetBot."""

    async def send(self, chat_id: str, text: str) -> str | None: ...
    async def send_card(self, chat_id: str, card: dict) -> str | None: ...
    async def update_card(self, message_id: str, card: dict) -> None: ...
    async def send_private(self, user_id: str, text: str,
                           preview: str = ...) -> bool: ...


class DeployFlow:
    def __init__(self, cfg: Config, channel: Channel, state: RunState,
                 metrics: MetricsStore) -> None:
        self.cfg = cfg
        self.channel = channel
        self.state = state
        self.metrics = metrics
        # Set by SignupFlow when self-serve registration is on (#160). A deploy whose
        # params carry "signup_id" reports its outcome there and sends NO password DM:
        # the customer owner signs in by emailed code or Google.
        self.signup_hooks = None

    # ------------------------------------------------------------ command entry

    async def request_deploy(self, *, chat_id: str, requester: str, org: str,
                             admin_email: str, github_repo: str, image: str | None) -> None:
        """Validate and post the confirm card. Nothing is mutated until Confirm."""
        await gitops.refresh(self.cfg)
        try:
            orggen.validate_slug(org, self.cfg.repo_dir)
        except orggen.OrgGenError as exc:
            await self.channel.send(chat_id, f"❌ {exc}")
            return
        if self.state.is_busy(org):
            await self.channel.send(chat_id, f"❌ a flow for `{org}` is already in flight")
            return
        try:
            resolved = image or await images.latest_main_tag(self.cfg)
            await images.verify_pullable(self.cfg, resolved)
        except images.ImageError as exc:
            await self.channel.send(chat_id, f"❌ {exc}")
            return

        self.state.busy_orgs.add(org)
        token = self.state.add_pending(PendingAction(
            kind="deploy",
            params={"org": org, "admin_email": admin_email,
                    "github_repo": github_repo, "image": resolved, "chat_id": chat_id},
            requester_id=requester,
            holds_busy=True,
        ))
        await self.channel.send_card(chat_id, cards.confirm_action(
            title=f"Onboard new org: {org}",
            body_md=(
                f"**Org:** `{org}` → {cards.link(gitops.org_url(self.cfg.repo_dir, org))}\n"
                f"**Admin:** {admin_email}\n"
                f"**Target repo:** {github_repo}\n"
                f"**Image:** `{resolved}`\n\n"
                "Creates the org's database, secrets, and Swarm stack. Idempotent — "
                "safe to retry on failure."
            ),
            token=token,
        ))

    async def request_retry(self, *, chat_id: str, requester: str, org: str) -> None:
        await gitops.refresh(self.cfg)
        if org not in gitops.list_orgs(self.cfg.repo_dir):
            await self.channel.send(chat_id, f"❌ no orgs/{org} — use `deploy {org}`")
            return
        if self.state.is_busy(org):
            await self.channel.send(chat_id, f"❌ a flow for `{org}` is already in flight")
            return
        image = await images.current_image(org) or await images.latest_main_tag(self.cfg)
        self.state.busy_orgs.add(org)
        token = self.state.add_pending(PendingAction(
            kind="retry",
            params={"org": org, "image": image, "chat_id": chat_id},
            requester_id=requester,
            holds_busy=True,
        ))
        await self.channel.send_card(chat_id, cards.confirm_action(
            title=f"Retry provisioning: {org}",
            body_md=f"Re-run provision.sh for `{org}` at `{image}` (idempotent).",
            token=token,
        ))

    async def request_redeploy(self, *, chat_id: str, requester: str, org: str) -> None:
        await gitops.refresh(self.cfg)
        if org not in gitops.list_orgs(self.cfg.repo_dir):
            await self.channel.send(chat_id, f"❌ no orgs/{org} — use `deploy {org}`")
            return
        image = await images.current_image(org)
        if image is None:
            await self.channel.send(
                chat_id, f"❌ `{org}` has no running service — use `retry {org}`")
            return
        if self.state.is_busy(org):
            await self.channel.send(chat_id, f"❌ a flow for `{org}` is already in flight")
            return
        self.state.busy_orgs.add(org)
        token = self.state.add_pending(PendingAction(
            kind="redeploy",
            params={"org": org, "image": image, "chat_id": chat_id},
            requester_id=requester,
            holds_busy=True,
        ))
        await self.channel.send_card(chat_id, cards.confirm_action(
            title=f"Redeploy: {org}",
            body_md=f"Rolling redeploy of `{org}` at its current image `{image}`.",
            token=token,
        ))

    # ------------------------------------------------------------ confirm entry

    async def execute(self, action: PendingAction) -> None:
        """Runs after an authorized Confirm tap. Owns busy_orgs cleanup."""
        org = action.params["org"]
        signup_id = action.params.get("signup_id")
        try:
            if action.kind == "deploy":
                await self._execute_deploy(action)
            else:  # retry | redeploy share the "existing org" path
                await self._execute_existing(action)
        except Exception as exc:
            # e.g. a GitError on push: it only reaches a log line otherwise, which would
            # strand a signup in "provisioning" with nobody told.
            if signup_id and self.signup_hooks:
                await self.signup_hooks.deploy_finished(
                    signup_id, org, False, f"{type(exc).__name__}: {exc}")
            raise
        finally:
            self.state.busy_orgs.discard(org)

    async def _execute_deploy(self, action: PendingAction) -> None:
        p = action.params
        org, chat_id, image = p["org"], p["chat_id"], p["image"]
        signup_id = p.get("signup_id")
        hooks = self.signup_hooks if signup_id else None

        # 1. Generate org files in the fresh clone; re-validate post-refresh (a racing
        #    manual onboarding may have landed since the confirm card went out).
        await gitops.refresh(self.cfg)
        try:
            generated = orggen.generate(
                repo_dir=self.cfg.repo_dir, org=org,
                domain=gitops.org_domain(self.cfg.repo_dir, org),
                admin_email=p["admin_email"], github_repo=p["github_repo"],
            )
        except orggen.OrgGenError as exc:
            await self.channel.send(chat_id, f"❌ {exc}")
            if hooks:
                await hooks.deploy_finished(signup_id, org, False, str(exc))
            return

        # 2. Audit trail BEFORE provisioning: the commit names the requester (and, for a
        #    self-serve request, its id — never the customer's details).
        if self.cfg.dry_run:
            sha = "dry-run"
        else:
            via = f"signup {signup_id}, approved by" if signup_id else "requested by"
            sha = await gitops.commit_and_push(self.cfg, paths=[f"orgs/{org}"],
                message=f"[skip ci] onboard {org} via fleet bot "
                        f"({via} {action.audit})")

        progress_id = await self.channel.send_card(chat_id, cards.progress(
            title=f"Onboarding {org}", done=["queued"], current="db",
            note=f"config commit `{sha}` · image `{image}`",
        ))

        # 3. Provision with live stage updates (serialized fleet-wide).
        record = await self._run(progress_id, f"Onboarding {org}",
                                 provisioner.provision, org, image, chat_id,
                                 kind="deploy", retry_kind="retry",
                                 requester=action.requester_id)
        if record is None:
            if hooks:
                await hooks.deploy_finished(signup_id, org, False,
                                            "provisioning failed — see the failure card")
            return

        # 4. Belt-and-braces beyond deploy.sh's own smoke — the result folds into the
        #    success card as a ⚠️ note rather than a separate chat message.
        console = gitops.org_url(self.cfg.repo_dir, org)
        ready = self.cfg.dry_run or await fleet_status.readyz_ok(console)
        if hooks:
            admin_note = ("customer owner — signs in by emailed code or Google; welcome "
                          "email follows once the owner account is confirmed")
        else:
            # 5. The password reaches chat exactly once per run: a DM to the requester.
            #    Sent before the success card so the card never claims a delivery that
            #    did not happen.
            delivered = await self._dm_credentials(
                action.requester_id, org,
                generated.admin_email, generated.admin_password)
            admin_note = None if delivered else "⚠️ password NOT delivered — see below"
        await self.channel.send_card(chat_id, cards.success(
            org=org, console=console,
            admin_email=generated.admin_email, image=image,
            duration_s=record.duration_s, readyz_ok=ready, admin_note=admin_note,
        ))
        if hooks:
            # 5'. Self-serve: no password anywhere. The hook confirms /readyz + the owner
            #     row, then marks the request ready, which queues the welcome email.
            await hooks.deploy_finished(signup_id, org, True)
        elif not delivered:
            await self._credentials_undelivered(chat_id, action.requester_id, org)

    async def _execute_existing(self, action: PendingAction) -> None:
        p = action.params
        org, chat_id, image = p["org"], p["chat_id"], p["image"]
        title = f"{'Retry' if action.kind == 'retry' else 'Redeploy'}: {org}"
        script = provisioner.provision if action.kind == "retry" else provisioner.deploy
        done = ["queued"] if action.kind == "retry" else ["queued", "db", "secrets", "schema"]
        progress_id = await self.channel.send_card(chat_id, cards.progress(
            title=title, done=done,
            current="db" if action.kind == "retry" else "deploy",
            note=f"image `{image}`",
        ))
        record = await self._run(progress_id, title, script, org, image, chat_id,
                                 kind=action.kind, retry_kind=action.kind,
                                 requester=action.requester_id)
        if record is not None:
            await self.channel.send(
                chat_id, f"✅ `{org}` {action.kind} done in {record.duration_s:g}s — "
                         f"{cards.link(gitops.org_url(self.cfg.repo_dir, org) + '/readyz')} "
                         f"is ready")
            if action.kind == "retry":
                if self.signup_hooks and self.signup_hooks.is_signup_org(org):
                    # A self-serve org: finish the request (welcome email), never DM
                    # the customer's password to an operator.
                    await self.signup_hooks.retry_finished(org)
                else:
                    await self._dm_creds_after_retry(action, org, chat_id)

    async def _dm_creds_after_retry(self, action: PendingAction, org: str,
                                    chat_id: str) -> None:
        """A retry usually completes an onboarding whose failed deploy never reached the
        credentials DM (the password lives only in memory on the deploy path). Re-read
        the creds from the org's encrypted secrets and DM whoever confirmed this retry —
        a redundant DM to an authorized operator beats an org nobody can log into.
        Plain redeploys of healthy orgs never re-DM (this hook is retry-only)."""
        try:
            creds = await orggen.read_admin_creds(
                self.cfg.repo_dir, org, self.cfg.age_key)
        except orggen.OrgGenError as exc:
            log.warning("[%s] admin-cred re-read failed: %s", org, exc)
            await self.channel.send(
                chat_id, f"⚠️ couldn't read `{org}` admin credentials from secrets.enc — "
                         f"if the onboarding DM never arrived, recover them manually")
            return
        if creds and action.requester_id:
            if not await self._dm_credentials(action.requester_id, org, *creds):
                await self._credentials_undelivered(chat_id, action.requester_id, org)

    async def _dm_credentials(self, user_id: str, org: str,
                              email: str, password: str) -> bool:
        """True when the DM reached the operator's 1:1 DM with the bot."""
        return await self.channel.send_private(
            user_id,
            f"One-time admin credentials for **{org}** "
            f"({cards.link(gitops.org_url(self.cfg.repo_dir, org))}):\n"
            f"email: `{email}`\npassword: `{password}`\n\n"
            f"Rotate it after first login (Account page).",
            preview=f"One-time admin credentials for {org} — open Slack to view",
        )

    async def _credentials_undelivered(self, chat_id: str, user_id: str, org: str) -> None:
        """Say so where the team can see it — and nothing secret with it."""
        await self.channel.send(
            chat_id,
            f"⚠️ `{org}` is up, but its admin credentials were NOT delivered: I could not "
            f"DM {cards.mention(user_id)}. Nothing secret was posted here. Open the bot's "
            f"Messages tab (App Home) once, then `retry {org}` re-sends them to whoever "
            f"confirms it — or read them from `orgs/{org}/secrets.enc` with the fleet "
            f"age key.")

    async def _run(self, progress_id: str | None, title: str, script, org: str,
                   image: str, chat_id: str, *, kind: str, retry_kind: str,
                   requester: str = "") -> OpRecord | None:
        """Run one provision/deploy subprocess with live card updates + timing.
        Returns the recorded OpRecord on success, None on failure (failure card posted)."""
        done: list[str] = ["queued"]
        current: list[str | None] = [None]
        timer = OpTimer(kind=kind, org=org, image=image, requester=requester)

        def on_stage(stage: str) -> None:
            if current[0]:
                done.append(current[0])
            current[0] = stage
            timer.mark(stage)
            if progress_id:
                asyncio.get_running_loop().create_task(
                    self.channel.update_card(progress_id, cards.progress(
                        title=title, done=done, current=stage,
                        note=f"image `{image}`")))

        try:
            async with self.state.exec_lock:
                await script(self.cfg, org, image, on_stage)
        except provisioner.ProvisionError as exc:
            self.metrics.record(timer.done(ok=False, error=f"failed at {exc.stage}"))
            retry_token = self.state.add_pending(PendingAction(
                kind=retry_kind, params={"org": org, "image": image, "chat_id": chat_id},
                requester_id="",  # whoever taps Retry is re-authorized at tap time
            ))
            failure_card = cards.failure(title=title, stage=exc.stage,
                                         log_tail=exc.log_tail, token=retry_token)
            if progress_id:
                await self.channel.update_card(progress_id, failure_card)
            else:
                await self.channel.send_card(chat_id, failure_card)
            return None
        if current[0]:
            done.append(current[0])
        record = timer.done(ok=True)
        self.metrics.record(record)
        if progress_id:
            await self.channel.update_card(progress_id, cards.progress(
                title=title, done=done + [k for k, _ in cards.STAGES],
                current=None, note=f"all stages complete · {record.duration_s:g}s"))
        return record
