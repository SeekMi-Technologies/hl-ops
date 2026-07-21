"""Parser unit tests for bot/fleet_status.py — no docker, no network.

The fragile surface is docker's `--format '{{json .}}'` field names; these fixtures
are the shapes docker 27.x emits (re-capture from the manager if a docker upgrade
changes them). Run with `pytest` from the repo root (pytest is dev-only, deliberately
not in bot/requirements.txt).
"""
from bot.fleet_status import (
    ServiceInfo,
    _human_bytes,
    _mem_to_bytes,
    group_stats_by_stack,
    parse_service_ls,
    parse_stack_ps,
    task_events,
)

SERVICE_LS_ROWS = [
    {"ID": "abc", "Name": "acme_core", "Mode": "replicated", "Replicas": "1/1",
     "Image": "ghcr.io/seekmi-technologies/hidden-layer:main-ab12cd3"},
    {"ID": "ghi", "Name": "embedder", "Mode": "replicated", "Replicas": "1/1",
     "Image": "ghcr.io/seekmi-technologies/hidden-layer:main-ab12cd3"},
    {"ID": "jkl", "Name": "traefik_traefik", "Mode": "replicated", "Replicas": "1/1",
     "Image": "traefik:v3.1"},
]

STACK_PS_ROWS = [
    {"Name": "acme_core.1", "Image": "hl:main-ab12cd3", "Node": "hl-manager",
     "DesiredState": "Running", "CurrentState": "Running 3 hours ago", "Error": ""},
    {"Name": "acme_core.1", "Image": "hl:main-90ef123", "Node": "hl-manager",
     "DesiredState": "Shutdown", "CurrentState": "Failed 4 hours ago",
     "Error": 'task: non-zero exit (137)'},
]

STATS_ROWS = [
    {"Name": "acme_core.1.x1y2z3", "CPUPerc": "3.10%", "MemUsage": "512MiB / 700MiB"},
    {"Name": "embedder.1.q9w8e7", "CPUPerc": "0.10%", "MemUsage": "890MiB / 2GiB"},
]


def test_parse_service_ls_splits_stack_and_service():
    infos = parse_service_ls(SERVICE_LS_ROWS)
    assert infos[0] == ServiceInfo(
        stack="acme", service="core", replicas="1/1",
        image="ghcr.io/seekmi-technologies/hidden-layer:main-ab12cd3")
    assert infos[0].tag == "main-ab12cd3"
    # A standalone service (no "_") keeps its full name as the stack.
    assert infos[1].stack == "embedder" and infos[1].service == ""
    assert infos[2].stack == "traefik"


def test_parse_stack_ps_keeps_error_and_states():
    tasks = parse_stack_ps(STACK_PS_ROWS)
    assert tasks[0].desired == "Running" and tasks[0].error == ""
    assert tasks[1].desired == "Shutdown"
    assert "non-zero exit" in tasks[1].error


def test_group_stats_sums_per_stack():
    grouped = dict(group_stats_by_stack(STATS_ROWS))
    # One task per org now (`core` only) — the group is just that task's usage.
    assert grouped["acme"] == "cpu 3.1% · mem 512.0MiB"
    assert grouped["embedder"] == "cpu 0.1% · mem 890.0MiB"


def test_task_events_surfaces_kill_reason():
    tasks = parse_stack_ps(STACK_PS_ROWS)
    events = task_events(tasks, "acme", "core")
    # Both acme_core tasks match; docker's order (running first, then the failed one).
    assert len(events) == 2
    assert events[0].startswith("✅")
    # The kill reason (exit 137) rides along on the failed task — the whole point.
    assert events[1].startswith("⚠️") and "137" in events[1]


def test_task_events_filters_by_service():
    tasks = parse_stack_ps(STACK_PS_ROWS)
    # No such service on this org → no events (was a live bug source pre-cleanup).
    assert task_events(tasks, "acme", "notion") == []
    assert task_events(tasks, "other", "core") == []


def test_mem_parsing_units():
    assert _mem_to_bytes("512MiB") == 512 * 2**20
    assert _mem_to_bytes("1.5GiB") == 1.5 * 2**30
    assert _mem_to_bytes("garbage") == 0.0


def test_human_bytes_roundtrip():
    assert _human_bytes(512 * 2**20) == "512.0MiB"
    assert _human_bytes(500) == "500B"
