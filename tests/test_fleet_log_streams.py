import asyncio
import re

import pytest

from bot.fleet_status import FleetStatusError, service_logs


def test_service_logs_keeps_both_streams_in_emitted_order(tmp_path, monkeypatch):
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        "test \"$*\" = 'service logs --timestamps --tail 200 --raw liveprod_core' || exit 2\n"
        "printf 'stdout first\\n'\n"
        "printf 'stderr second\\n' >&2\n"
        "printf 'stdout third\\n'\n"
    )
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))

    assert asyncio.run(service_logs("liveprod", "core", 200)).splitlines() == [
        "stdout first", "stderr second", "stdout third",
    ]


def test_service_log_failure_does_not_put_partial_logs_in_error(tmp_path, monkeypatch):
    docker = tmp_path / "docker"
    docker.write_text("#!/bin/sh\nprintf 'sensitive log fragment\\n' >&2\nexit 7\n")
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))

    with pytest.raises(FleetStatusError, match=re.escape("docker service logs failed: exit 7")):
        asyncio.run(service_logs("liveprod", "core", 200))
