"""Deny-by-default authz for the fleet bot.

The operator allowlist (FLEETBOT_ALLOWED_OPEN_IDS) is required for EVERYTHING.
The chat gate depends on what is being asked:

  - fleet mutations (and every card tap) must happen in THE ops group chat
    (FLEETBOT_OPS_CHAT_ID) so they stay peer-visible and audited;
  - read-only commands (Command.dm_ok) are also allowed in a DM — reads need no
    peer audit, and the bot log still records who ran what. Per-command
    enforcement lives in commands.dispatch; here we only admit ops-chat + DM
    and reject every other group chat outright.

Every denial is logged with who/where — silence is how a probing attempt hides.
"""
from __future__ import annotations

import logging

from .config import Config

log = logging.getLogger("fleetbot.auth")


def check(cfg: Config, *, chat_id: str, open_id: str) -> str | None:
    """Full two-gate check (ops chat AND allowlist) — used for card taps, which
    only exist for mutations. None = allowed; a string = denial reason."""
    if chat_id != cfg.ops_chat_id:
        log.warning("denied: wrong chat (chat_id=%s open_id=%s)", chat_id, open_id)
        return "I only take commands in the fleet ops chat."
    return _check_operator(cfg, chat_id=chat_id, open_id=open_id)


def check_message(cfg: Config, *, chat_id: str, chat_type: str,
                  open_id: str) -> str | None:
    """Message gate: allowlist always; chat must be the ops chat or a DM (the
    per-command dm_ok split happens in dispatch). None = allowed."""
    denial = _check_operator(cfg, chat_id=chat_id, open_id=open_id)
    if denial:
        return denial
    if chat_id == cfg.ops_chat_id or chat_type != "group":
        return None
    log.warning("denied: wrong chat (chat_id=%s open_id=%s)", chat_id, open_id)
    return "I only take commands in the fleet ops chat (or a DM for read-only commands)."


def _check_operator(cfg: Config, *, chat_id: str, open_id: str) -> str | None:
    if open_id not in cfg.allowed_open_ids:
        log.warning("denied: open_id not allowlisted (chat_id=%s open_id=%s)",
                    chat_id, open_id)
        return "You are not on the fleet operator allowlist."
    return None
