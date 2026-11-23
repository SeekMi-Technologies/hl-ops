"""Fleet bot entrypoint — wires Slack (Socket Mode) to the command registry and flows.

Runs as `python -m bot.app`. One outbound WebSocket carries everything Slack sends —
mentions, DMs, the `/fleet` slash command and button taps — so the manager still takes
no inbound traffic. Every envelope is acknowledged the moment it arrives (Slack allows
three seconds) and handled in its own task: the checks and fleet operations behind a
command take far longer than that.

Whatever the entry point, the order is the same: drop redeliveries, check workspace +
operator + channel (bot/auth.py), and only then touch any state.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections import OrderedDict
from typing import Any

from . import auth, cards, commands, gitops, slack_render
from .config import Config, load
from .delete_flow import DeleteFlow
from .deploy_flow import DeployFlow
from .metrics import MetricsStore
from .mailer import Mailer, read_credentials
from .schema_flow import SchemaFlow
from .signup_api import SignupApi
from .signup_flow import SignupFlow
from .slack_channel import SlackCallError, SlackChannel, SlackWeb
from .state import RunState
from .upgrade_flow import UpgradeFlow

log = logging.getLogger("fleetbot")

SLASH_COMMAND = "/fleet"
SEEN_MAX = 2000


class FleetBot(SlackChannel):
    def __init__(self, cfg: Config, web: Any = None) -> None:
        super().__init__(cfg, web)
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
        self.bot_user_id = ""
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._tasks: set[asyncio.Task] = set()

    # -------------------------------------------------------------- inbound

    def _first_delivery(self, key: str) -> bool:
        """False for something already handled — Slack redelivers after a reconnect or
        a slow ack, and the same message can arrive as two event types."""
        if not key:
            return True
        if key in self._seen:
            log.info("dropping redelivery %s", key)
            return False
        self._seen[key] = None
        while len(self._seen) > SEEN_MAX:
            self._seen.popitem(last=False)
        return True

    async def handle(self, kind: str, payload: dict[str, Any]) -> None:
        """One Socket Mode envelope, already acknowledged."""
        if kind == "events_api":
            await self._handle_event(payload)
        elif kind == "slash_commands":
            await self._handle_slash(payload)
        elif kind == "interactive" and payload.get("type") == "block_actions":
            await self._handle_tap(payload)

    async def _handle_event(self, payload: dict[str, Any]) -> None:
        event = payload.get("event") or {}
        kind = event.get("type")
        if kind not in ("app_mention", "message"):
            return
        # Bots (ourselves included), edits, deletions, joins: never commands.
        if (event.get("subtype") or event.get("bot_id") or event.get("edited")
                or not event.get("user") or event["user"] == self.bot_user_id):
            return
        team_id, user_id = payload.get("team_id", ""), event["user"]
        channel_id = event.get("channel", "")
        if payload.get("is_ext_shared_channel") or event.get("user_team", team_id) != team_id:
            log.warning("denied: shared channel or external user (channel=%s user=%s)",
                        channel_id, user_id)
            return
        is_dm = kind == "message" and event.get("channel_type") == "im"
        if kind == "message" and not is_dm:
            return  # group DMs and channel chatter are not addressed to the bot
        if not (self._first_delivery(f"event:{payload.get('event_id', '')}")
                and self._first_delivery(f"message:{channel_id}:{event.get('ts', '')}")):
            return
        text, mentioned = slack_render.normalize_inbound(event.get("text", ""),
                                                         self.bot_user_id)
        if not is_dm and not mentioned:
            return  # the bot was named mid-sentence, not asked for anything
        # Channel gate: the ops channel takes everything; an allowlisted operator's DM
        # takes read-only (dm_ok) commands — dispatch enforces the per-command split.
        # Any other channel is denied, so fleet mutations stay peer-visible and audited.
        denial = auth.check_message(self.cfg, team_id=team_id, channel_id=channel_id,
                                    is_dm=is_dm, user_id=user_id)
        if denial:
            if team_id == self.cfg.slack_team_id:
                await self.send(channel_id, f"🚫 {denial}")
            return
        await commands.dispatch(self, chat_id=channel_id, sender=user_id, text=text,
                                in_ops_chat=channel_id == self.cfg.ops_chat_id)

    async def _handle_slash(self, payload: dict[str, Any]) -> None:
        if payload.get("command") != SLASH_COMMAND:
            return
        if not self._first_delivery(f"slash:{payload.get('trigger_id', '')}"):
            return
        team_id, user_id = payload.get("team_id", ""), payload.get("user_id", "")
        channel_id = payload.get("channel_id", "")
        response_url = payload.get("response_url", "")
        in_ops = channel_id == self.cfg.ops_chat_id
        denial = auth.check_operator(self.cfg, team_id=team_id, channel_id=channel_id,
                                     user_id=user_id)
        if denial:
            await self.respond(response_url, f"🚫 {denial}")
            return
        if not in_ops and channel_id != await self.dm_channel(user_id):
            # A slash command can be typed anywhere; only two places count.
            log.warning("denied: /fleet outside ops channel and bot DM (channel=%s user=%s)",
                        channel_id, user_id)
            await self.respond(response_url, "🚫 Use `/fleet` in the fleet ops channel, or "
                                             "in our DM for read-only commands.")
            return
        text, _ = slack_render.normalize_inbound(payload.get("text", ""))
        text = text or "help"
        command = commands.lookup(text)
        if command is None:
            await self.respond(response_url, "unknown command — try `/fleet help`")
            return
        if in_ops:
            # Nobody else saw this typed. Say who asked for what before acting on it;
            # a mutation that cannot be announced does not run.
            announced = await self.send(
                channel_id, f"🧾 {cards.mention(user_id)} ran "
                            f"`{SLASH_COMMAND} {commands.audit_text(text)}`")
            if announced is None and not command.dm_ok:
                await self.respond(response_url, "❌ I could not post to the ops channel, "
                                                 "so nothing was run. Am I still a member?")
                return
        elif not command.dm_ok:
            log.warning("denied: mutation %s outside ops channel (sender=%s)",
                        command.name, user_id)
            await self.respond(response_url, f"🚫 `{command.name}` is a fleet mutation — "
                                             "run it in the ops channel so it stays "
                                             "peer-visible.")
            return
        await commands.dispatch(self, chat_id=channel_id, sender=user_id, text=text,
                                in_ops_chat=in_ops)

    async def _handle_tap(self, payload: dict[str, Any]) -> None:
        actions = payload.get("actions") or [{}]
        try:
            value = json.loads(actions[0].get("value") or "")
        except ValueError:
            return
        if not (isinstance(value, dict) and value.get("fb") in ("confirm", "signup")):
            return
        if not self._first_delivery(f"tap:{payload.get('trigger_id', '')}"):
            return
        user = payload.get("user") or {}
        operator = user.get("id", "")
        team_id = (payload.get("team") or {}).get("id", "")
        container = payload.get("container") or {}
        chat_id = (payload.get("channel") or {}).get("id") or container.get("channel_id", "")
        # Reauthorize the tap BEFORE its single-use token is consumed: an outsider's
        # tap must not burn a confirm an operator is about to use.
        denial = auth.check(self.cfg, team_id=team_id, channel_id=chat_id, user_id=operator)
        if not denial and user.get("team_id", team_id) != team_id:
            denial = "This bot only serves its own workspace."
        if denial:
            await self.respond(payload.get("response_url", ""), f"🚫 {denial}")
            return
        message_ts = (payload.get("message") or {}).get("ts") or container.get("message_ts", "")
        message_id = slack_render.encode_ref(team_id, chat_id, message_ts)

        if value["fb"] == "signup":
            # Self-serve review card: the request id IS the state (landing store,
            # compare-and-swap), so there is no pending token to expire or lose.
            if self.signup_flow is None:
                await self.send(chat_id, "❌ self-serve signups are not enabled on this bot")
                return
            sid = str(value.get("id", ""))
            log.info("signup card %s on %s by %s", value.get("decision"), sid[:8], operator)
            if value.get("decision") == "approve":
                await self.signup_flow.approve(sid, operator, message_id=message_id)
            elif value.get("decision") == "reject":
                await self.signup_flow.reject(sid, operator, message_id=message_id)
            return

        token = str(value.get("token", ""))
        approve = value.get("decision") == "approve"
        action = self.state.take_pending(token)
        if action is None:
            await self.update_card(message_id, cards.decided(
                title="expired", approved=False,
                status="This request expired or was already handled — re-run the command."))
            return
        who = (f"Requested by {cards.mention(action.requester_id)} · " if action.requester_id
               else "") + f"{'confirmed' if approve else 'cancelled'} by {cards.mention(operator)}"
        if not approve:
            self.state.release(action)
            log.info("%s %s cancelled by %s (requested by %s)", action.kind,
                     action.orgs, operator, action.requester_id or "-")
            await self.update_card(message_id, cards.decided(
                title=action.kind, approved=False,
                status=f"Cancelled — nothing was changed.\n{who}."))
            return

        if not action.holds_busy:
            # A failure-card Retry claimed nothing when it was posted, and the org may have
            # moved on since (someone ran `redeploy`). Gate it like a fresh request.
            busy = [o for o in action.orgs if self.state.is_busy(o)]
            if busy:
                await self.update_card(message_id, cards.decided(
                    title=action.kind, approved=False,
                    status=f"A flow for {', '.join(busy)} is already in flight — "
                           f"retry once it finishes."))
                return
            if action.kind != "delete":  # delete_flow.execute claims for itself
                self.state.busy_orgs.update(action.orgs)

        # Ack instantly (buttons gone → no double-fire), then run the flow.
        action.confirmed_by = operator
        if not action.requester_id:
            action.requester_id = operator  # Retry buttons bind at tap time
        log.info("%s %s confirmed by %s (requested by %s)", action.kind, action.orgs,
                 operator, action.requester_id)
        await self.update_card(message_id, cards.decided(
            title=f"{action.kind} {action.params.get('org', '')}",
            approved=True, status=f"⏳ running — progress follows below.\n{who}."))
        if action.kind == "upgrade":
            await self.upgrade_flow.execute(action)
        elif action.kind == "delete":  # failure-card Retry — owns its busy_orgs add
            await self.delete_flow.execute(action)
        else:
            await self.deploy_flow.execute(action)

    # -------------------------------------------------------------- lifecycle

    def _spawn(self, kind: str, payload: dict[str, Any]) -> None:
        """Run a handler apart from the socket loop. Held on self (an unreferenced task
        can be garbage-collected mid-flight) and its crash always surfaced — a
        swallowed handler error looks exactly like "the bot ignored me"."""
        task = asyncio.get_running_loop().create_task(self.handle(kind, payload))
        self._tasks.add(task)

        def done(t: asyncio.Task) -> None:
            self._tasks.discard(t)
            if not t.cancelled() and t.exception() is not None:
                exc = t.exception()
                log.error("handler crashed: %s: %s", type(exc).__name__, exc)

        task.add_done_callback(done)

    async def verify_identity(self) -> None:
        """Fail closed unless the bot token belongs to the configured workspace."""
        try:
            who = await self._call("auth.test")
        except SlackCallError as exc:
            raise SystemExit(f"fleet bot: Slack auth.test failed: {exc}") from exc
        if who.get("team_id") != self.cfg.slack_team_id:
            raise SystemExit(
                f"fleet bot: the bot token belongs to workspace {who.get('team_id')}, "
                f"not FLEETBOT_SLACK_TEAM_ID={self.cfg.slack_team_id} — refusing to start")
        self.bot_user_id = who.get("user_id", "")
        if not self.bot_user_id:
            raise SystemExit("fleet bot: Slack auth.test returned no bot user id")

    async def run(self) -> None:
        from slack_sdk.socket_mode.aiohttp import SocketModeClient
        from slack_sdk.socket_mode.response import SocketModeResponse

        if self.web is None:
            self.web = SlackWeb(self.cfg.slack_bot_token)
        await self.verify_identity()
        await gitops.ensure_clone(self.cfg)
        socket = SocketModeClient(app_token=self.cfg.slack_app_token,
                                  web_client=self.web.client)

        async def on_request(client: Any, request: Any) -> None:
            await client.send_socket_mode_response(
                SocketModeResponse(envelope_id=request.envelope_id))
            self._spawn(request.type, request.payload)

        socket.socket_mode_request_listeners.append(on_request)
        await socket.connect()
        log.info("fleet bot online (workspace %s, ops channel %s, %d operators%s)",
                 self.cfg.slack_team_id, self.cfg.ops_chat_id,
                 len(self.cfg.allowed_user_ids), ", DRY RUN" if self.cfg.dry_run else "")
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
