"""The bot's Slack transport: Web API calls out, Socket Mode envelopes in.

Socket Mode keeps the manager free of inbound ports — the bot dials Slack, exactly as
it dialled Feishu's long connection. `SlackWeb` is the thin, replaceable edge around
slack_sdk; `SlackChannel` is the outbound surface the flows use (send / send_card /
update_card / send_private) and owns everything that makes posting safe to do from a
long-running fleet operation: rate-limit backoff, coalesced progress edits, and
failures that are logged and returned rather than raised into a flow.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable

from . import slack_render
from .config import Config

log = logging.getLogger("fleetbot.slack")

MAX_RATE_LIMIT_WAIT_S = 60.0
RATE_LIMIT_RETRIES = 4
UPDATE_MIN_INTERVAL_S = 1.2   # chat.update is ~50/min per workspace; stay well under


class SlackCallError(Exception):
    """A Web API call that did not succeed. `retry_after` is set for HTTP 429."""

    def __init__(self, error: str, *, retry_after: float | None = None) -> None:
        super().__init__(error)
        self.error = error
        self.retry_after = retry_after


class SlackWeb:
    """slack_sdk behind one method, so everything above it can be tested without it."""

    def __init__(self, bot_token: str) -> None:
        from slack_sdk.web.async_client import AsyncWebClient

        self.client = AsyncWebClient(token=bot_token)

    async def call(self, method: str, **params: Any) -> dict[str, Any]:
        from slack_sdk.errors import SlackApiError

        try:
            response = await getattr(self.client, method.replace(".", "_"))(**params)
        except SlackApiError as exc:
            retry_after = None
            if exc.response.status_code == 429:
                try:
                    retry_after = float(exc.response.headers.get("Retry-After", 1))
                except (TypeError, ValueError):
                    retry_after = 1.0
            raise SlackCallError(str(exc.response.get("error") or exc),
                                 retry_after=retry_after) from exc
        except Exception as exc:  # connection reset, timeout, DNS
            raise SlackCallError(f"{type(exc).__name__}: {exc}") from exc
        return response.data if isinstance(response.data, dict) else {}

    async def respond(self, response_url: str, text: str) -> None:
        """An ephemeral reply to a slash command or a tap — seen only by its author."""
        from slack_sdk.webhook.async_client import AsyncWebhookClient

        if not response_url.startswith("https://hooks.slack.com/"):
            raise SlackCallError("unexpected response_url")
        try:
            await AsyncWebhookClient(response_url).send(
                text=text, response_type="ephemeral", replace_original=False)
        except Exception as exc:
            raise SlackCallError(f"{type(exc).__name__}: {exc}") from exc


class SlackChannel:
    def __init__(self, cfg: Config, web: Any, *,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self.cfg = cfg
        self.web = web
        self._sleep = sleep
        self._dm_channels: dict[str, str] = {}
        self._latest: dict[str, tuple[list[dict[str, Any]], str]] = {}
        self._flushers: dict[str, asyncio.Task[None]] = {}
        self._next_update: dict[str, float] = {}

    async def _call(self, method: str, **params: Any) -> dict[str, Any]:
        """One Web API call, waiting out rate limits as Slack asks (Retry-After)."""
        for attempt in range(RATE_LIMIT_RETRIES + 1):
            try:
                return await self.web.call(method, **params)
            except SlackCallError as exc:
                if exc.retry_after is None or attempt == RATE_LIMIT_RETRIES:
                    raise
                wait = min(max(exc.retry_after, 0.0), MAX_RATE_LIMIT_WAIT_S)
                log.warning("%s rate limited — retrying in %.0fs", method, wait)
                await self._sleep(wait)
        raise AssertionError("unreachable")

    async def _post(self, channel_id: str, blocks: list[dict[str, Any]],
                    fallback: str) -> str | None:
        try:
            resp = await self._call("chat.postMessage", channel=channel_id, text=fallback,
                                    blocks=blocks, unfurl_links=False, unfurl_media=False)
        except SlackCallError as exc:
            log.error("post to %s failed: %s", channel_id, exc)
            return None
        return slack_render.encode_ref(self.cfg.slack_team_id,
                                       resp.get("channel") or channel_id, resp["ts"])

    # ------------------------------------------------------------- outbound API

    async def send(self, chat_id: str, text: str) -> str | None:
        return await self._post(chat_id, *slack_render.render_text(text))

    async def send_card(self, chat_id: str, card: dict) -> str | None:
        return await self._post(chat_id, *slack_render.render_card(card))

    async def update_card(self, message_id: str, card: dict) -> None:
        """Replace a posted card in place. Progress edits arriving faster than Slack
        takes them are coalesced — the newest state wins, so the final card is never
        stuck behind a queue of stale ones. Never raises: a card that cannot be
        updated must not fail, or re-run, the fleet operation it reports on."""
        ref = slack_render.decode_ref(message_id)
        if ref is None or ref[0] != self.cfg.slack_team_id:
            # e.g. a signup review card posted to Feishu before the move.
            log.info("not updating a card that is not in this workspace: %s", message_id)
            return
        self._latest[message_id] = slack_render.render_card(card)
        task = self._flushers.get(message_id)
        if task is None or task.done():
            task = asyncio.get_running_loop().create_task(self._flush(message_id, ref))
            self._flushers[message_id] = task
        await asyncio.shield(task)

    async def _flush(self, message_id: str, ref: tuple[str, str, str]) -> None:
        loop = asyncio.get_running_loop()
        try:
            while message_id in self._latest:
                wait = self._next_update.get(message_id, 0.0) - loop.time()
                if wait > 0:
                    await self._sleep(wait)
                blocks, fallback = self._latest.pop(message_id)
                try:
                    await self._call("chat.update", channel=ref[1], ts=ref[2],
                                     text=fallback, blocks=blocks)
                except Exception as exc:
                    # Keep draining: a newer edit (the final card, a Retry button) may
                    # have queued behind the one that just failed.
                    log.warning("card update failed: %s: %s", type(exc).__name__, exc)
                self._next_update[message_id] = loop.time() + UPDATE_MIN_INTERVAL_S
        finally:
            self._flushers.pop(message_id, None)
            if len(self._next_update) > 500:
                now = loop.time()
                self._next_update = {k: v for k, v in self._next_update.items() if v > now}

    async def dm_channel(self, user_id: str) -> str | None:
        """The 1:1 DM between the bot and one operator, opened explicitly — never
        guessed from a channel id, and never a group DM."""
        if user_id in self._dm_channels:
            return self._dm_channels[user_id]
        try:
            resp = await self._call("conversations.open", users=user_id)
        except SlackCallError as exc:
            log.error("could not open a DM with %s: %s", user_id, exc)
            return None
        channel = resp.get("channel") or {}
        channel_id = str(channel.get("id") or "")
        if not channel_id.startswith("D") or channel.get("is_im") is False:
            log.error("conversations.open for %s did not return a 1:1 DM", user_id)
            return None
        self._dm_channels[user_id] = channel_id
        return channel_id

    async def send_private(self, user_id: str, text: str,
                           preview: str = "Private message from the fleet bot") -> bool:
        """Deliver `text` to one allowlisted operator's 1:1 DM and nowhere else.
        Returns False when it was not delivered; the text is never logged and never
        falls back to a channel. The message's `text` fallback — what push
        notifications, lock screens and notification emails show — is `preview`, never
        `text`, so a secret stays inside the Slack client."""
        if user_id not in self.cfg.allowed_user_ids:
            log.error("refusing a private delivery to non-operator %s", user_id)
            return False
        channel_id = await self.dm_channel(user_id)
        if channel_id is None:
            return False
        blocks, _ = slack_render.render_text(text)
        return await self._post(channel_id, blocks, preview) is not None

    async def respond(self, response_url: str, text: str) -> None:
        if not response_url:
            return
        try:
            await self.web.respond(response_url, slack_render.to_mrkdwn(text))
        except SlackCallError as exc:
            log.warning("ephemeral reply failed: %s", exc)
