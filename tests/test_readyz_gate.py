"""Readiness gates must include Postgres rather than dependency-free liveness."""

import asyncio
from pathlib import Path

from bot import fleet_status


ROOT = Path(__file__).resolve().parent.parent


class _Response:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def test_fleet_probe_targets_readyz(monkeypatch):
    seen = {}

    def urlopen(request, timeout):
        seen["url"] = request.full_url
        seen["agent"] = request.headers["User-agent"]
        seen["timeout"] = timeout
        return _Response()

    monkeypatch.setattr(fleet_status.urllib.request, "urlopen", urlopen)

    assert asyncio.run(fleet_status.readyz_ok("https://mark12.stevin.app", timeout=3.0))
    assert seen == {
        "url": "https://mark12.stevin.app/readyz",
        "agent": "hl-fleetbot/1.0",
        "timeout": 3.0,
    }


def test_fleet_probe_fails_closed(monkeypatch):
    def fail(*_args, **_kwargs):
        raise TimeoutError("database unavailable")

    monkeypatch.setattr(fleet_status.urllib.request, "urlopen", fail)
    assert not asyncio.run(fleet_status.readyz_ok("https://mark12.stevin.app"))


def test_deploy_smoke_uses_readiness_not_liveness():
    script = (ROOT / "bin" / "deploy.sh").read_text()
    assert 'url="https://${ORG}.${DOMAIN}/readyz"' in script
    assert 'url="https://${ORG}.${DOMAIN}/healthz"' not in script
