"""Bot self-metrics: how long fleet operations take, and a recent-op history.

Unlike the rest of the bot's state (in-memory, re-derived from git + the swarm), an
operation's DURATION cannot be recovered after the fact — so records persist to a small
JSON ring buffer on the /opt/hl-fleet volume, OUTSIDE the git clone a deploy resets. It
is an explicitly disposable cache: a missing/corrupt file loads as empty history, never
a broken bot. Dry-run neither reads nor writes it (its durations are meaningless); the
`history` command shows canned data instead, like the other _fake_* rehearsal paths.
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field

from .config import Config

log = logging.getLogger("fleetbot.metrics")

MAX_RECORDS = 200


@dataclass
class OpRecord:
    ts_epoch: float                # wall-clock start (for "when")
    kind: str                      # deploy | retry | redeploy | upgrade | delete
    #                              | backup | restore | rehearse (schema_flow)
    org: str
    ok: bool
    duration_s: float
    image: str = ""
    stages: list[tuple[str, float]] = field(default_factory=list)  # (stage, seconds)
    requester: str = ""
    error: str = ""


class OpTimer:
    """Times one fleet mutation and its stage transitions (monotonic clock).

    mark(stage) is fed from the same on_stage callback that drives the progress card,
    so per-stage durations come for free — no new parsing.
    """

    def __init__(self, *, kind: str, org: str, image: str = "", requester: str = "") -> None:
        self.kind = kind
        self.org = org
        self.image = image
        self.requester = requester
        self._t0 = time.monotonic()
        self._ts = time.time()
        self._last = self._t0
        self.stages: list[tuple[str, float]] = []

    def mark(self, stage: str) -> None:
        now = time.monotonic()
        self.stages.append((stage, round(now - self._last, 1)))
        self._last = now

    def done(self, *, ok: bool, error: str = "") -> OpRecord:
        return OpRecord(
            ts_epoch=self._ts, kind=self.kind, org=self.org, ok=ok,
            duration_s=round(time.monotonic() - self._t0, 1),
            image=self.image, stages=list(self.stages),
            requester=self.requester, error=error)


class MetricsStore:
    """Bounded, best-effort persisted op history. Single-writer (the bot loop)."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.path = cfg.metrics_path
        self._records: list[OpRecord] = [] if cfg.dry_run else self._load()

    def _load(self) -> list[OpRecord]:
        try:
            raw = json.loads(self.path.read_text())
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as exc:
            log.warning("metrics file unreadable (%s) — starting empty", exc)
            return []
        out: list[OpRecord] = []
        for d in raw if isinstance(raw, list) else []:
            try:
                out.append(OpRecord(
                    ts_epoch=float(d["ts_epoch"]), kind=str(d["kind"]),
                    org=str(d["org"]), ok=bool(d["ok"]),
                    duration_s=float(d["duration_s"]), image=str(d.get("image", "")),
                    stages=[(str(s), float(t)) for s, t in d.get("stages", [])],
                    requester=str(d.get("requester", "")), error=str(d.get("error", ""))))
            except (KeyError, TypeError, ValueError):
                continue  # skip a malformed row, keep the rest
        return out[-MAX_RECORDS:]

    def record(self, rec: OpRecord) -> None:
        if self.cfg.dry_run:
            return
        self._records.append(rec)
        del self._records[:-MAX_RECORDS]
        self._save()

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps([asdict(r) for r in self._records]))
            os.replace(tmp, self.path)  # atomic swap — no half-written file on crash
        except OSError as exc:
            log.warning("metrics save failed: %s", exc)

    def recent(self, *, org: str | None = None, limit: int = 10) -> list[OpRecord]:
        """Newest-first, optionally filtered to one org."""
        if self.cfg.dry_run:
            return _fake_records(org)[:limit]
        rows = [r for r in self._records if org is None or r.org == org]
        return list(reversed(rows))[:limit]


def _fake_records(org: str | None) -> list[OpRecord]:
    now = time.time()
    recs = [
        OpRecord(ts_epoch=now - 90, kind="upgrade", org="acme", ok=True, duration_s=42.3,
                 image="main-ab12cd3", stages=[("deploy", 38.1), ("smoke", 4.2)]),
        OpRecord(ts_epoch=now - 3600, kind="deploy", org="gingiris", ok=False,
                 duration_s=71.5, image="main-ab12cd3",
                 stages=[("db", 5.1), ("secrets", 2.0), ("deploy", 64.4)],
                 error="failed at deploy"),
    ]
    return [r for r in recs if org is None or r.org == org]
