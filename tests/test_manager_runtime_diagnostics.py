"""No network/Docker. Fixtures mirror Docker JSON rows and Python stderr traces."""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "runtime_diagnostics", ROOT / ".github/scripts/manager-runtime-diagnostics.py")
diag = importlib.util.module_from_spec(spec)
spec.loader.exec_module(diag)
TASK = "a" * 25


def test_health_timings_keep_only_numeric_allowlisted_fields():
    body = 'Realtime health probe diagnostics=' + json.dumps({
        "status": 200, "outcome": "response", "private": "private-value",
        "timing_ms": {"pre_handler": 3000.2, "lookup": 42, "total": 3042.2,
                      "executor_queue": "private-token", "resume": True,
                      "private": 123},
    })
    result = diag.diagnostic_line(body, "mark12_core")
    assert result == {"time": "", "kind": "realtime_health", "status": 200,
                      "outcome": "response", "timing_ms": {
                          "pre_handler": 3000.2, "lookup": 42, "total": 3042.2}}
    assert diag.diagnostic_line(body, "traefik_traefik") is None


@pytest.mark.parametrize("value", [True, "private", -1, float("nan"), float("inf"), 86400001, 10 ** 1000])
def test_health_diagnostics_reject_non_numeric_or_unbounded_lag(value):
    assert diag.health_metadata('Realtime event loop diagnostics=' + json.dumps({"lag_ms": value})) is None


@pytest.mark.parametrize("payload", ["null", "[]", "{", "[" * 2500,
                                    '{"status":true,"outcome":"response","timing_ms":{}}',
                                    '{"status":200,"outcome":"private","timing_ms":{}}'])
def test_health_diagnostics_reject_invalid_envelopes(payload):
    assert diag.health_metadata('Realtime health probe diagnostics=' + payload) is None


def test_event_loop_diagnostics_keep_only_lag():
    assert diag.diagnostic_line('Realtime event loop diagnostics={"lag_ms":1234.5,"token":"private"}',
                                "mark12_core") == {
        "time": "", "kind": "realtime_loop_lag", "lag_ms": 1234.5,
    }


def test_successful_docker_logs_keeps_stderr(monkeypatch):
    commands = []

    def run(argv, *, stdout, stderr, universal_newlines, errors, timeout, check):
        commands.append(argv)
        # Only arguments supported by the manager's observed Python 3.6 runtime.
        assert stdout == stderr == subprocess.PIPE
        assert universal_newlines and timeout == 25 and errors == "replace"
        assert check is False
        if argv[1:3] == ["service", "ps"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "ID": TASK, "DesiredState": "Running", "CurrentState": "Running 1 hour ago",
                "Node": "worker", "Error": ""}), "")
        return subprocess.CompletedProcess(argv, 0, "irrelevant stdout\n", '\n'.join([
            '2026-09-03T02:00:00Z Traceback (most recent call last):',
            '2026-09-03T02:00:00Z   File "/app/voice.py", line 42, in create_session',
            '2026-09-03T02:00:00Z RuntimeError: private task contents',
        ]))

    monkeypatch.setattr(diag.subprocess, "run", run)
    report = diag.collect_service("mark12_core")
    task = report["tasks"][0]
    assert task["stderr_lines"] == 3 and task["stdout_omitted"] == 1
    assert [event["kind"] for event in task["events"]] == ["traceback", "frame", "exception"]
    assert all(event["stream"] == "stderr" for event in task["events"])
    assert "private task contents" not in json.dumps(report)
    assert commands[1] == ["docker", "service", "logs", "--timestamps", "--raw",
                           "--since", "2h", "--tail", "600", TASK]


@pytest.mark.parametrize("payload", [
    'user said email person@example.com; password=secret',
    '[parameters: ("private task", "sk-secret")]',
    '{"transcript":"private task","authorization":"Bearer token"}',
    '2026-09-03T02:00:00Z | ERROR | hidden_layer.app:42 - private task sk-secret',
    'ValueError: private task sk-secret',
    'Realtime session transport failed: {"body":"private task"}',
])
def test_application_content_is_not_exported(payload):
    result = json.dumps(diag.diagnostic_line(payload, "mark12_core"))
    for value in ("private task", "person@example.com", "sk-secret", "password=secret"):
        assert value not in result


def test_schema_and_safe_realtime_metadata_survive():
    result = diag.diagnostic_line('sqlalchemy.exc.ProgrammingError: relation "realtime_leases" does not exist', "mark12_core")
    assert result["type"] == "sqlalchemy.exc.ProgrammingError"
    assert result["schema_error"] == 'relation "realtime_leases" does not exist'
    result = diag.diagnostic_line('2026-09-03T02:00:00Z | WARNING | voice:252 - Realtime session transport failed: ConnectTimeout', "mark12_core")
    assert result["message"].endswith("ConnectTimeout")
    # Exact message at voice.py:create_realtime_session:260 in the deployed candidate.
    result = diag.diagnostic_line('2026-09-03T02:00:00Z | WARNING | hidden_layer.console.routers.voice:create_realtime_session:260 - Realtime session provider rejected request: 400', "mark12_core")
    assert result["message"] == "Realtime session provider rejected request: 400"


def test_proxy_logs_expose_categories_not_other_org_requests():
    result = diag.diagnostic_line('2026-09-03T02:00:00Z ERR error="connection refused" url="https://other-org.test/?key=secret"', "traefik_traefik")
    assert result["categories"] == ["connection_refused"]
    assert "other-org" not in json.dumps(result) and "secret" not in json.dumps(result)


def test_provider_metadata_is_projected_from_allowlisted_fields_only():
    envelope = {"category": "quota", "code": "credit_balance_exhausted",
                "error_type": "insufficient_quota", "request_id": "req_" + "a" * 32,
                "retry_after": None, "message": "private task sk-secret"}
    line = ('2026-09-03T02:00:00Z | WARNING | voice:260 - '
            'Realtime session provider rejected request: 429 diagnostics=' + json.dumps(envelope))
    result = diag.diagnostic_line(line, "mark12_core")
    assert result["kind"] == "realtime_provider"
    assert result["code"] == "credit_balance_exhausted" and result["status"] == 429
    assert result["request_id"] == "req_" + "a" * 32
    assert "private" not in json.dumps(result) and "sk-secret" not in json.dumps(result)


@pytest.mark.parametrize("envelope", [
    '"private task"', '["private task"]', 'not json private task',
    '[' * 2000 + '0' + ']' * 2000,
    json.dumps({"code": ["private task"], "category": "private task",
                "error_type": "sk-secret", "request_id": "sk-secret", "retry_after": "private task"}),
])
def test_provider_metadata_invalid_fields_cannot_leak_or_crash(envelope):
    result = diag.diagnostic_line(
        'Realtime session provider rejected request: 429 diagnostics=' + envelope, "mark12_core")
    assert result["status"] == 429 and result["code"] == "unknown"
    assert "private task" not in json.dumps(result) and "sk-secret" not in json.dumps(result)


def test_provider_metadata_rate_limit_delay_is_retained():
    result = diag.provider_metadata('Realtime session provider rejected request: 429 diagnostics='
                                   + json.dumps({"code": "slow_down", "retry_after": "60"}))
    assert result["code"] == "slow_down" and result["retry_after_seconds"] == 60


@pytest.mark.parametrize("failure,expected", [("exit", "docker_exit_1"), ("timeout", "timeout")])
def test_command_failures_fail_closed_without_raw_buffers(monkeypatch, failure, expected):
    def fail(argv, **kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, 25, output="sk-secret", stderr="private task")
        return subprocess.CompletedProcess(argv, 1, "", "sk-secret")
    monkeypatch.setattr(diag.subprocess, "run", fail)
    result = diag.collect_service("mark12_core")
    assert result["errors"] == ["task_list:" + expected]
    assert "sk-secret" not in json.dumps(result)


def test_scope_and_task_id_are_not_arbitrary_commands(monkeypatch):
    with pytest.raises(ValueError):
        diag.collect_service("other_core")
    monkeypatch.setattr(diag.subprocess, "run", lambda argv, **kwargs:
                        subprocess.CompletedProcess(argv, 0, '{"ID":"; rm -rf /"}', ""))
    assert diag.collect_service("mark12_core")["errors"] == ["task_list:invalid_task_id"]


def test_invalid_task_list_is_reported_without_payload(monkeypatch):
    monkeypatch.setattr(diag.subprocess, "run", lambda argv, **kwargs:
                        subprocess.CompletedProcess(argv, 0, '["private task"]', ""))
    assert diag.collect_service("mark12_core")["errors"] == ["task_list:invalid_json"]


def test_workflow_is_opt_in_readonly_and_avoids_deploy_push_paths():
    workflow = (ROOT / ".github/workflows/manager-diagnostics.yml").read_text()
    assert "inputs.mark12_runtime_logs && inputs.prune_unused_images" in workflow
    assert "< .github/scripts/manager-runtime-diagnostics.py" in workflow
    assert "'python3 -'" in workflow
    assert "persist-credentials: false" in workflow
    assert "timeout-minutes: 10" in workflow
    script = (ROOT / ".github/scripts/manager-runtime-diagnostics.py").read_text()
    for mutation in ("docker exec", "docker update", "docker restart", "docker stack", "docker system prune"):
        assert mutation not in script
