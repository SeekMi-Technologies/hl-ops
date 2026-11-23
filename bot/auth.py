"""Deny-by-default authz for the fleet bot.

Every entry point — a mention, a DM, a `/fleet` slash command, a button tap — passes
the same gates before anything is dispatched:

  - the workspace must be THE workspace (FLEETBOT_SLACK_TEAM_ID);
  - the user must be on the operator allowlist (FLEETBOT_ALLOWED_USER_IDS), by stable
    Slack user id, never by display name;
  - fleet mutations (and every card tap) must happen in THE ops channel
    (FLEETBOT_OPS_CHANNEL_ID) so they stay peer-visible and audited;
  - read-only commands (Command.dm_ok) are also allowed in the operator's 1:1 DM with
    the bot — reads need no peer audit, and the bot log still records who ran what.
    Per-command enforcement lives in commands.dispatch; here we only admit the ops
    channel + that DM and reject every other channel and group DM outright.

Every denial is logged with who/where — silence is how a probing attempt hides.
"""
from __future__ import annotations

import logging

from .config import Config

log = logging.getLogger("fleetbot.auth")


def check(cfg: Config, *, team_id: str, channel_id: str, user_id: str) -> str | None:
    """Full check (workspace AND ops channel AND allowlist) — used for card taps,
    which only exist for mutations. None = allowed; a string = denial reason."""
    denial = check_operator(cfg, team_id=team_id, channel_id=channel_id, user_id=user_id)
    if denial:
        return denial
    if channel_id != cfg.ops_chat_id:
        log.warning("denied: wrong channel (channel=%s user=%s)", channel_id, user_id)
        return "I only take commands in the fleet ops channel."
    return None


def check_message(cfg: Config, *, team_id: str, channel_id: str, is_dm: bool,
                  user_id: str) -> str | None:
    """Message gate: workspace and allowlist always; the channel must be the ops
    channel or the operator's 1:1 DM with the bot (the per-command dm_ok split happens
    in dispatch). None = allowed."""
    denial = check_operator(cfg, team_id=team_id, channel_id=channel_id, user_id=user_id)
    if denial:
        return denial
    if channel_id == cfg.ops_chat_id or is_dm:
        return None
    log.warning("denied: wrong channel (channel=%s user=%s)", channel_id, user_id)
    return ("I only take commands in the fleet ops channel "
            "(or our DM for read-only commands).")


def check_operator(cfg: Config, *, team_id: str, channel_id: str,
                   user_id: str) -> str | None:
    """Workspace and allowlist only — the part every entry point shares."""
    if not team_id or team_id != cfg.slack_team_id:
        log.warning("denied: wrong workspace (team=%s channel=%s user=%s)",
                    team_id, channel_id, user_id)
        return "This bot only serves its own workspace."
    if not user_id or user_id not in cfg.allowed_user_ids:
        log.warning("denied: user not allowlisted (channel=%s user=%s)",
                    channel_id, user_id)
        return "You are not on the fleet operator allowlist."
    return None
