"""In-memory run state: pending confirmations + execution locks.

All state is process-local by design — a bot restart drops pending confirm cards (their
taps then say "expired, re-run the command"), which is the safe failure mode. The real
fleet state lives in git (orgs/*) and the swarm; the bot re-derives everything from those.
"""
from __future__ import annotations

import asyncio
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

# A confirm card older than this can't be tapped into action anymore.
PENDING_TTL_S = 15 * 60
# An armed `delete <org>` must be confirmed (typed) within this window.
DELETE_ARM_TTL_S = 5 * 60


@dataclass
class PendingAction:
    kind: str                 # "deploy" | "retry" | "redeploy" | "upgrade" | "delete"
    params: dict[str, Any]
    requester_open_id: str
    created: float = field(default_factory=time.monotonic)

    @property
    def expired(self) -> bool:
        return time.monotonic() - self.created > PENDING_TTL_S


class RunState:
    def __init__(self) -> None:
        self.pending: dict[str, PendingAction] = {}
        # Serializes every provision/deploy subprocess — one fleet mutation at a time
        # (mirrors what the CI concurrency group did in the workflow-based variant).
        self.exec_lock = asyncio.Lock()
        # Slugs with an in-flight flow (confirm pending or executing) — blocks dupes.
        self.busy_orgs: set[str] = set()
        # Armed `delete <org>` requests awaiting the typed confirm. Deliberately NOT
        # in busy_orgs: an unconfirmed arm must never wedge the slug — it just expires.
        self.armed_deletes: dict[str, PendingAction] = {}

    def arm_delete(self, org: str, action: PendingAction) -> None:
        """Arm (or re-arm — overwrite is the refresh) a delete for the org."""
        self.armed_deletes[org] = action
        self._sweep()

    def take_armed_delete(self, org: str) -> PendingAction | None:
        """Consume the armed delete (single-use). None = never armed or expired."""
        action = self.armed_deletes.pop(org, None)
        if action is None or time.monotonic() - action.created > DELETE_ARM_TTL_S:
            return None
        return action

    def add_pending(self, action: PendingAction) -> str:
        token = secrets.token_urlsafe(16)
        self.pending[token] = action
        self._sweep()
        return token

    def take_pending(self, token: str) -> PendingAction | None:
        """Consume a token (single-use). None = unknown/expired."""
        action = self.pending.pop(token, None)
        if action is None or action.expired:
            return None
        return action

    def _sweep(self) -> None:
        now = time.monotonic()
        for org in [o for o, a in self.armed_deletes.items()
                    if now - a.created > DELETE_ARM_TTL_S]:
            del self.armed_deletes[org]  # never held busy_orgs — nothing to free
        for token in [t for t, a in self.pending.items() if a.expired]:
            expired = self.pending.pop(token)
            # Free every org the expired confirm was holding ("orgs" for upgrade-all,
            # "org" for single-org flows) so a stale card can't wedge the fleet.
            for org in expired.params.get("orgs") or [expired.params.get("org", "")]:
                self.busy_orgs.discard(org)
