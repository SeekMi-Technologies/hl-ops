"""Unit tests for bot/metrics.py — no docker, no network, tmp-file backed.

MetricsStore only reads cfg.metrics_path + cfg.dry_run, so a SimpleNamespace stands in
for the full Config here.
"""
import time
from types import SimpleNamespace

from bot.metrics import MAX_RECORDS, MetricsStore, OpRecord, OpTimer


def _cfg(tmp_path, dry_run=False):
    return SimpleNamespace(metrics_path=tmp_path / "m.json", dry_run=dry_run)


def _rec(org="acme", kind="deploy", ok=True, ts=None):
    return OpRecord(ts_epoch=ts if ts is not None else time.time(), kind=kind, org=org,
                    ok=ok, duration_s=1.0, stages=[("db", 0.5)])


def test_record_roundtrip_persists(tmp_path):
    cfg = _cfg(tmp_path)
    MetricsStore(cfg).record(_rec(org="acme"))
    # A fresh store reads it back from disk (survives a bot restart).
    assert [r.org for r in MetricsStore(cfg).recent()] == ["acme"]


def test_recent_newest_first_and_org_filter(tmp_path):
    s = MetricsStore(_cfg(tmp_path))
    s.record(_rec(org="acme", ts=1))
    s.record(_rec(org="iris", ts=2))
    s.record(_rec(org="acme", ts=3))
    assert [r.ts_epoch for r in s.recent()] == [3, 2, 1]           # newest first
    assert [r.org for r in s.recent(org="acme")] == ["acme", "acme"]


def test_bound_enforced(tmp_path):
    s = MetricsStore(_cfg(tmp_path))
    for i in range(MAX_RECORDS + 25):
        s.record(_rec(ts=i))
    kept = s.recent(limit=MAX_RECORDS + 100)
    assert len(kept) == MAX_RECORDS
    assert min(r.ts_epoch for r in kept) == 25   # the 25 oldest were evicted


def test_corrupt_file_tolerated(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.metrics_path.write_text("{ this is not json")
    s = MetricsStore(cfg)          # must not raise
    assert s.recent() == []
    s.record(_rec())               # and recovers to a good file
    assert len(MetricsStore(cfg).recent()) == 1


def test_dry_run_never_writes(tmp_path):
    cfg = _cfg(tmp_path, dry_run=True)
    s = MetricsStore(cfg)
    s.record(_rec())
    assert not cfg.metrics_path.exists()   # dry-run never touches the file
    assert len(s.recent()) >= 1            # canned data instead, for card rehearsal


def test_optimer_produces_record():
    t = OpTimer(kind="deploy", org="acme", image="img")
    t.mark("db")
    t.mark("deploy")
    rec = t.done(ok=True)
    assert rec.kind == "deploy" and rec.org == "acme" and rec.ok
    assert [s for s, _ in rec.stages] == ["db", "deploy"]
    assert rec.duration_s >= 0
