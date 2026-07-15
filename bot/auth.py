"""Deny-by-default authz for the fleet bot.

Two independent gates, BOTH required (a compromised chat membership alone must not grant
fleet powers, and an allowlisted operator must still act in the auditable ops chat):

  1. the message/card-tap happens in THE ops group chat (FLEETBOT_OPS_CHAT_ID), and
  2. the sender/tapper open_id is on the operator allowlist (FLEETBOT_ALLOWED_OPEN_IDS).

Every denial is logged with who/where — silence is how a probing attempt hides.
"""
from __future__ import annotations

import logging

from .config import Config

log = logging.getLogger("fleetbot.auth")


def check(cfg: Config, *, chat_id: str, open_id: str) -> str | None:
    """None = allowed; a string = denial reason (safe to show the denied user)."""
    if chat_id != cfg.ops_chat_id:
        log.warning("denied: wrong chat (chat_id=%s open_id=%s)", chat_id, open_id)
        return "I only take commands in the fleet ops chat."
    if open_id not in cfg.allowed_open_ids:
        log.warning("denied: open_id not allowlisted (chat_id=%s open_id=%s)", chat_id, open_id)
        return "You are not on the fleet operator allowlist."
    return None
