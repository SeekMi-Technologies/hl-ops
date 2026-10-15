"""Create only the shared Live Docker secret. Compatible with manager Python 3.6.

No plaintext files, rotation, or operations on unrelated shared secrets. Existing
secrets are immutable and stay unchanged even when currently unused.
"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAME = "realtime_api_key"


def _run(args, stdin=None):
    return subprocess.run(  # noqa: UP022 - manager ships Python 3.6
        args, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        check=False,
    )


def _exists():
    return _run(["docker", "secret", "inspect", NAME]).returncode == 0


def main():
    if _exists():
        print("  kept shared realtime_api_key (create-only)")
        return 0
    result = _run([
        "sops", "--decrypt", "--input-type", "dotenv", "--output-type", "dotenv",
        str(ROOT / "shared" / "secrets.enc"),
    ])
    if result.returncode:
        raise ValueError("shared Live secret decryption failed")
    value = None
    for line in result.stdout.decode().splitlines():
        if line.startswith(NAME + "="):
            if value is not None:
                raise ValueError("duplicate shared Live field")
            value = line.split("=", 1)[1]
    if not value:
        print("  skip shared realtime_api_key (optional/unset)")
        return 0
    if len(value) > 4096 or any(c.isspace() for c in value):
        raise ValueError("invalid shared Live value")
    result = _run(["docker", "secret", "create", NAME, "-"], value.encode())
    # Two independent org deployments can race on the first creation. Docker names
    # are unique; accept another winner, but propagate any failure without a winner.
    if result.returncode and not _exists():
        raise ValueError("shared Live Docker secret creation failed")
    print("  ensured shared realtime_api_key (create-only)")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError):
        # Tool errors can contain sensitive input: never echo captured stderr.
        print("shared Live materialization refused", file=sys.stderr)
        raise SystemExit(2)
