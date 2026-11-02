"""Fleet bot entrypoint — wires the Feishu channel to the command registry and flows.

Runs as `python -m bot.app`. Mirrors the app repo's channel plumbing
(Hidden_Layer_Internal encoder/channels/feishu.py): the lark-channel-sdk drives the WS
long-connection on its own background loop; every handler hops onto OUR loop via
run_coroutine_threadsafe, and that future's exception is always surfaced (a swallowed
dispatch error looks exactly like "the bot ignored me").
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import logging
from typing import Any

from lark_channel import FEISHU_DOMAIN, LARK_DOMAIN
from lark_channel import FeishuChannel as SdkChannel

from . import auth, commands, gitops, slash
from .config import Config, load
from .delete_flow import DeleteFlow
from .deploy_flow import DeployFlow
from .metrics import MetricsStore
from .mailer import Mailer, read_credentials
from .schema_flow import SchemaFlow
from .signup_api import SignupApi
from .signup_flow import SignupFlow
from .state import RunState
from .upgrade_flow import UpgradeFlow
from . import cards

log = logging.getLogger("fleetbot")


def _surface_dispatch_error(future: concurrent.futures.Future) -> None:
    exc = future.exception()
    if exc is not None:
        log.error("dispatched handler crashed: %s: %s", type(exc).__name__, exc)


class FleetBot:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.state = RunState()
        self.metrics = MetricsStore(cfg)
        self.deploy_flow = DeployFlow(cfg, self, self.state, self.metrics)
        self.upgrade_flow = UpgradeFlow(cfg, self, self.state, self.metrics)
        self.delete_flow = DeleteFlow(cfg, self, self.state, self.metrics)
        self.schema_flow = SchemaFlow(cfg, self, self.state, self.metrics)
        self.signup_flow: SignupFlow | None = None
        if cfg.signups_enabled:
            self.signup_flow = SignupFlow(
                cfg, self, self.state, self.deploy_flow,
                SignupApi(cfg.signup_api_url, cfg.signup_token),
                Mailer(cfg.smtp, lambda: read_credentials(cfg.repo_dir, cfg.age_key),
                       dry_run=cfg.dry_run))
        self._signup_task: asyncio.Task | None = None
        self._sdk: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None

    # ------------------------------------------------------------- outbound API

    async def send(self, chat_id: str, text: str) -> str | None:
        result = await self._sdk.send(chat_id, text)
        if not result.success:
            log.error("send to %s failed: %s", chat_id, result.error)
            return None
        return result.message_id

    async def send_card(self, chat_id: str, card: dict) -> str | None:
        result = await self._sdk.send(chat_id, {"card": card})
        if not result.success:
            log.error("card send to %s failed: %s", chat_id, result.error)
            return None
        return result.message_id

    async def update_card(self, message_id: str, card: dict) -> None:
        try:
            await self._sdk.update_card(message_id, card)
        except Exception as exc:  # progress cosmetics must never kill a flow
            log.warning("card update failed: %s: %s", type(exc).__name__, exc)

    # -------------------------------------------------------------- inbound

    def _dispatch(self, coro: Any) -> None:
        if self._loop is None or not self._loop.is_running():
            log.error("DROPPING event — bot loop not running")
            return
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        future.add_done_callback(_surface_dispatch_error)

    async def _handle_message(self, m: Any) -> None:
        chat_type = m.chat_type or "p2p"
        # Group: only when @-mentioned (an ops chat has plenty of non-bot chatter).
        if chat_type == "group" and not (m.mentioned_bot or m.mentioned_all):
            return
        text = (m.content_text or "").strip()
        # Strip the @mention token the SDK leaves in content_text.
        text = " ".join(w for w in text.split() if not w.startswith("@")).strip()
        # Chat gate: ops chat takes everything; a DM from an allowlisted operator takes
        # read-only (dm_ok) commands — dispatch enforces the per-command split. Any
        # other group chat is denied, so fleet mutations stay peer-visible and audited.
        reply_to = m.chat_id if chat_type == "group" else m.sender_id
        denial = auth.check_message(self.cfg, chat_id=m.chat_id, chat_type=chat_type,
                                    open_id=m.sender_id)
        if denial:
            await self.send(reply_to, f"🚫 {denial}")
            return
        await commands.dispatch(self, chat_id=reply_to, sender=m.sender_id, text=text,
                                in_ops_chat=m.chat_id == self.cfg.ops_chat_id)

    async def _handle_card_action(self, ev: Any) -> None:
        value = getattr(ev.action, "value", None)
        if not (isinstance(value, dict) and value.get("fb") in ("confirm", "signup")):
            return
        operator = getattr(getattr(ev, "operator", None), "open_id", "") or ""
        chat_id = ev.chat_id or operator
        denial = auth.check(self.cfg, chat_id=chat_id, open_id=operator)
        if denial:
            if operator:
                await self.send(operator, f"🚫 {denial}")
            return

        if value["fb"] == "signup":
            # Self-serve review card: the request id IS the state (landing store,
            # compare-and-swap), so there is no pending token to expire or lose.
            if self.signup_flow is None:
                await self.send(chat_id, "❌ self-serve signups are not enabled on this bot")
                return
            sid = str(value.get("id", ""))
            log.info("signup card %s on %s by %s", value.get("decision"), sid[:8], operator)
            if value.get("decision") == "approve":
                await self.signup_flow.approve(sid, operator, message_id=ev.message_id)
            elif value.get("decision") == "reject":
                await self.signup_flow.reject(sid, operator, message_id=ev.message_id)
            return

        token = str(value.get("token", ""))
        approve = value.get("decision") == "approve"
        action = self.state.take_pending(token)
        if action is None:
            await self.update_card(ev.message_id, cards.decided(
                title="expired", approved=False,
                status="This request expired or was already handled — re-run the command."))
            return
        if not approve:
            self.state.release(action)
            await self.update_card(ev.message_id, cards.decided(
                title=action.kind, approved=False, status="Cancelled — nothing was changed."))
            return

        if not action.holds_busy:
            # A failure-card Retry claimed nothing when it was posted, and the org may have
            # moved on since (someone ran `redeploy`). Gate it like a fresh request.
            busy = [o for o in action.orgs if self.state.is_busy(o)]
            if busy:
                await self.update_card(ev.message_id, cards.decided(
                    title=action.kind, approved=False,
                    status=f"A flow for {', '.join(busy)} is already in flight — "
                           f"retry once it finishes."))
                return
            if action.kind != "delete":  # delete_flow.execute claims for itself
                self.state.busy_orgs.update(action.orgs)

        # Ack instantly (buttons gone → no double-fire), then run the flow.
        if not action.requester_open_id:
            action.requester_open_id = operator  # Retry buttons bind at tap time
        await self.update_card(ev.message_id, cards.decided(
            title=f"{action.kind} {action.params.get('org', '')}",
            approved=True, status="⏳ running — progress follows below."))
        if action.kind == "upgrade":
            await self.upgrade_flow.execute(action)
        elif action.kind == "delete":  # failure-card Retry — owns its busy_orgs add
            await self.delete_flow.execute(action)
        else:
            await self.deploy_flow.execute(action)

    # -------------------------------------------------------------- lifecycle

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        await gitops.ensure_clone(self.cfg)
        sdk = SdkChannel(
            app_id=self.cfg.feishu_app_id,
            app_secret=self.cfg.feishu_app_secret,
            domain=LARK_DOMAIN if self.cfg.feishu_domain == "lark" else FEISHU_DOMAIN,
        )
        sdk.on("message", lambda m: self._dispatch(self._handle_message(m)))
        sdk.on("cardAction", lambda ev: self._dispatch(self._handle_card_action(ev)))
        self._sdk = sdk
        await sdk.start_background(timeout=30.0)
        # Discoverability only — needs the app_slash_command scopes + a republished
        # app version; until then this logs a warning and typed commands are
        # unaffected.
        await slash.sync_panel(sdk)
        log.info("fleet bot online (ops chat %s, %d operators%s)",
                 self.cfg.ops_chat_id, len(self.cfg.allowed_open_ids),
                 ", DRY RUN" if self.cfg.dry_run else "")
        if self.signup_flow is not None:
            # Held on self: an unreferenced task can be garbage-collected mid-flight.
            self._signup_task = asyncio.create_task(self.signup_flow.run())
        while True:
            await asyncio.sleep(3600)  # Phase-3 monitor loop hooks in here


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(FleetBot(load()).run())


if __name__ == "__main__":
    main()
