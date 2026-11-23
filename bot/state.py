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
# An armed `delete <org>` / `restore <org> <dump>` must be confirmed (typed) within this
# window. Both are irreversible and neither is confirmable by tapping a card.
DELETE_ARM_TTL_S = 5 * 60


@dataclass
class PendingAction:
    kind: str                 # "deploy" | "retry" | "redeploy" | "upgrade" | "delete"
    params: dict[str, Any]
    requester_id: str
    created: float = field(default_factory=time.monotonic)
    # True only when the flow put the card's orgs into busy_orgs before posting it. A
    # failure-path Retry card never claimed anything, so its expiry must free nothing —
    # otherwise it could unlock an org another flow is executing on right now.
    holds_busy: bool = False
    # The operator whose tap or typed confirm released the action — kept beside the
    # requester so the audit trail names both when they differ.
    confirmed_by: str = ""

    @property
    def audit(self) -> str:
        """Who to name in a commit message or log line for this action."""
        if self.confirmed_by and self.confirmed_by != self.requester_id:
            return f"{self.requester_id or 'unknown'}, confirmed by {self.confirmed_by}"
        return self.requester_id

    @property
    def expired(self) -> bool:
        return time.monotonic() - self.created > PENDING_TTL_S

    @property
    def orgs(self) -> list[str]:
        """The slugs this card is about: "orgs" for upgrade-all, "org" otherwise."""
        return list(self.params.get("orgs") or [self.params.get("org", "")])


class RunState:
    def __init__(self) -> None:
        self.pending: dict[str, PendingAction] = {}
        # Serializes every provision/deploy subprocess — one fleet mutation at a time
        # (mirrors what the CI concurrency group did in the workflow-based variant).
        self.exec_lock = asyncio.Lock()
        # Slugs with an in-flight flow (confirm pending or executing) — blocks dupes.
        self.busy_orgs: set[str] = set()
        # Armed destructive requests awaiting a TYPED confirm, keyed (kind, org).
        # Deliberately NOT in busy_orgs: an unconfirmed arm must never wedge the slug —
        # it just expires.
        self.armed: dict[tuple[str, str], PendingAction] = {}

    def arm(self, kind: str, org: str, action: PendingAction) -> None:
        """Arm (or re-arm — overwrite is the refresh) a typed-confirm act for the org.

        Two kinds share this: `delete` and `restore`. Both destroy something that cannot
        be recovered by re-running anything, so both cost a typed slug rather than a tap,
        and neither may be confirmed by a card another operator can brush."""
        self.armed[(kind, org)] = action
        self._sweep()

    def take_armed(self, kind: str, org: str) -> PendingAction | None:
        """Consume the armed act (single-use). None = never armed or expired."""
        action = self.armed.pop((kind, org), None)
        if action is None or time.monotonic() - action.created > DELETE_ARM_TTL_S:
            return None
        return action

    # The delete flow's original spelling, kept so its call sites read as they did.
    def arm_delete(self, org: str, action: PendingAction) -> None:
        self.arm("delete", org, action)

    def take_armed_delete(self, org: str) -> PendingAction | None:
        return self.take_armed("delete", org)

    def add_pending(self, action: PendingAction) -> str:
        token = secrets.token_urlsafe(16)
        self.pending[token] = action
        self._sweep()
        return token

    def take_pending(self, token: str) -> PendingAction | None:
        """Consume a token (single-use). None = unknown/expired."""
        # Sweep first so an expired card frees its busy_orgs on the way out — popping it
        # here and returning None used to leave the slug "in flight" until a restart.
        self._sweep()
        action = self.pending.pop(token, None)
        if action is None or action.expired:
            return None
        return action

    def is_busy(self, org: str) -> bool:
        """True while a flow for the org is pending or executing. Sweeps expired confirm
        cards first, so a card nobody tapped stops blocking the slug after PENDING_TTL_S."""
        self._sweep()
        return org in self.busy_orgs

    def release(self, action: PendingAction) -> None:
        """Free the orgs a card claimed — a no-op for a card that never claimed any."""
        if action.holds_busy:
            for org in action.orgs:
                self.busy_orgs.discard(org)
            action.holds_busy = False

    def _sweep(self) -> None:
        now = time.monotonic()
        for key in [k for k, a in self.armed.items()
                    if now - a.created > DELETE_ARM_TTL_S]:
            del self.armed[key]  # never held busy_orgs — nothing to free
        for token in [t for t, a in self.pending.items() if a.expired]:
            # Free what the expired confirm was holding so a stale card can't wedge the
            # fleet — and only that, so a stale Retry card can't unlock a live flow.
            self.release(self.pending.pop(token))
