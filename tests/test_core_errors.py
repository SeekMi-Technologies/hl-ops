"""The core-errors workflow prints error blocks only, redacted, and changes nothing."""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".github/scripts/core-errors.py"
WORKFLOW = ROOT / ".github/workflows/core-errors.yml"

_spec = importlib.util.spec_from_file_location("hl_core_errors", SCRIPT)
core_errors = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(core_errors)

INFO = "2026-01-02 03:04:05.678 | INFO     | hidden_layer.x:run:10 - user said: my password is hunter2"
ERROR = "2026-01-02 03:04:06.000 | ERROR    | hidden_layer.runtime.pipeline:handle:840 - commander failed"
TRACE = [
    "Traceback (most recent call last):",
    '  File "/app/src/hidden_layer/engines/text/progress.py", line 110, in get_response',
    "    return await self._inner.get_response(prompt, api_key)",
    "                 │                        │       └ 'sk-abcdefghijklmnop1234'",
    "                 └ <Model object at 0x7f>",
    "openai.BadRequestError: Error code: 400 - {'error': {'message': 'bad field'}}",
]


def _run(text: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *args], input=text,
                          capture_output=True, text=True)


def test_only_error_blocks_survive_and_diagnose_values_are_dropped():
    out = "\n".join(core_errors.summarize([INFO, ERROR, *TRACE, INFO], 5))
    assert "commander failed" in out
    assert "openai.BadRequestError: Error code: 400" in out
    assert "progress.py" in out
    assert "hunter2" not in out and "user said" not in out
    assert "sk-abcdefghijklmnop1234" not in out and "Model object" not in out


def test_identical_errors_collapse_with_a_count():
    later = ERROR.replace("03:04:06", "03:09:59")
    out = core_errors.summarize([ERROR, *TRACE, INFO, later, *TRACE], 5)
    assert out[0] == "=== seen 2x; latest occurrence ==="
    assert "03:09:59" in out[1]
    assert sum(line.startswith("===") for line in out) == 1


def test_limit_keeps_the_most_recent_distinct_blocks():
    lines = [ERROR.replace("commander failed", f"failure {i}") for i in range(4)]
    out = "\n".join(core_errors.summarize(lines, 2))
    assert "failure 3" in out and "failure 2" in out
    assert "failure 1" not in out
    assert "(2 older distinct error(s) not shown)" in out


def test_bare_traceback_without_a_log_record_is_kept():
    out = "\n".join(core_errors.summarize([INFO, *TRACE], 5))
    assert "openai.BadRequestError" in out


def test_credentials_and_addresses_are_redacted():
    secrets = {
        "Authorization: Bearer abcdefghijklmnop": "abcdefghijklmnop",
        "key sk-0123456789abcdef used": "sk-0123456789abcdef",
        "slack xoxb-1234567890-abcdef": "xoxb-1234567890-abcdef",
        "gh ghp_0123456789abcdefghijABCDEFGHIJ": "ghp_0123456789abcdefghijABCDEFGHIJ",
        "api_key='supersecretvalue'": "supersecretvalue",
        "postgres://app:pgpassw0rd@db:5432/x": "pgpassw0rd",
        "from person@example.com": "person@example.com",
        "blob " + "Ab3" * 20: "Ab3" * 20,
    }
    for text, secret in secrets.items():
        line = ERROR + " " + text
        assert secret not in "\n".join(core_errors.summarize([line], 5)), text


def test_long_lines_and_long_blocks_are_truncated():
    long_line = ERROR + " " + "word " * 400
    out = core_errors.summarize([long_line, *[f"  frame {i}" for i in range(500)]], 5)
    assert all(len(line) <= core_errors.MAX_LINE + 20 for line in out)
    assert len(out) <= core_errors.MAX_BLOCK_LINES + 4
    assert "…[block truncated]" in out


def test_empty_window_says_so_and_cli_rejects_a_bad_limit():
    ok = _run(INFO + "\n")
    assert ok.returncode == 0
    assert ok.stdout.strip() == "no ERROR records or tracebacks in the window"
    assert _run("", "--limit", "0").returncode == 2
    assert _run("", "--limit", "21").returncode == 2


def test_workflow_is_read_only_and_validates_every_input():
    text = WORKFLOW.read_text()
    workflow = yaml.safe_load(text)
    assert workflow["permissions"] == {"contents": "read"}
    assert set(workflow[True]) == {"workflow_dispatch"}
    steps = workflow["jobs"]["read"]["steps"]
    validate, read = steps[1]["run"], steps[2]["run"]
    # Inputs reach the shell only through env, never by ${{ }} interpolation into a script.
    assert "${{" not in validate and "${{" not in read
    for name in ("ORG", "SINCE", "LIMIT"):
        assert f'"${name}" =~ ^' in validate
    assert 'orgs/$ORG/config.toml' in validate
    remote = re.search(r'"(docker service inspect.*?)" \\', read, re.S).group(1)
    commands = [part.strip().split()[:3] for part in remote.replace("2>&1", "").split("&&")]
    assert commands == [["docker", "service", "inspect"], ["docker", "service", "logs"]]
    assert "| python3 .github/scripts/core-errors.py" in read
    assert "set -o pipefail" in read


def test_validation_patterns_accept_and_reject_the_right_values():
    validate = yaml.safe_load(WORKFLOW.read_text())["jobs"]["read"]["steps"][1]["run"]
    patterns = dict(re.findall(r'"\$(\w+)" =~ (\S+) \]\]', validate))
    cases = {
        "ORG": (["acme", "a1-b2"], ["", "Acme", "a_b", "a;rm", "-a", "a b", "a'b"]),
        "SINCE": (["30m", "1h", "24h", "9999m"], ["", "25h", "0h", "2d", "1h;id", "h"]),
        "LIMIT": (["1", "5", "20"], ["0", "21", "", "5;", "-1"]),
    }
    for name, (good, bad) in cases.items():
        for value, expected in [(v, True) for v in good] + [(v, False) for v in bad]:
            got = subprocess.run(["bash", "-c", f'[[ "$1" =~ {patterns[name]} ]]', "_", value])
            assert (got.returncode == 0) is expected, (name, value)
