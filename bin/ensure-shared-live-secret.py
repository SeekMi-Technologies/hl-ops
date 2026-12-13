"""Create only the shared Live Docker secret. Compatible with manager Python 3.6.

No plaintext files, rotation, or operations on unrelated shared secrets. Existing
secrets are immutable and stay unchanged even when currently unused.

    ensure-shared-live-secret.py [<name>]

The name defaults to realtime_api_key. A versioned name (realtime_api_key_<version>) is how
a replacement value reaches the fleet: it is created once from the current ciphertext and
never changed afterwards. bin/deploy.sh passes the name bin/render.py resolved for the org.
"""
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIELD = "realtime_api_key"
_NAME = re.compile(r"realtime_api_key(_[a-z0-9]+)?\Z")


def _run(args, stdin=None):
    return subprocess.run(  # noqa: UP022 - manager ships Python 3.6
        args, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        check=False,
    )


def _exists(name):
    return _run(["docker", "secret", "inspect", name]).returncode == 0


def main(argv):
    if len(argv) > 1:
        raise ValueError("usage")
    name = argv[0] if argv else FIELD
    if not _NAME.match(name):
        raise ValueError("bad live_secret name")
    if _exists(name):
        print(f"  kept shared {name} (create-only)")
        return 0
    result = _run([
        "sops", "--decrypt", "--input-type", "dotenv", "--output-type", "dotenv",
        str(ROOT / "shared" / "secrets.enc"),
    ])
    if result.returncode:
        raise ValueError("shared Live secret decryption failed")
    value = None
    for line in result.stdout.decode().splitlines():
        if line.startswith(FIELD + "="):
            if value is not None:
                raise ValueError("duplicate shared Live field")
            value = line.split("=", 1)[1]
    if not value:
        if name != FIELD:
            raise ValueError("no shared Live value to create the configured secret from")
        print("  skip shared realtime_api_key (optional/unset)")
        return 0
    if len(value) > 4096 or any(c.isspace() for c in value):
        raise ValueError("invalid shared Live value")
    result = _run(["docker", "secret", "create", name, "-"], value.encode())
    # Two independent org deployments can race on the first creation. Docker names
    # are unique; accept another winner, but propagate any failure without a winner.
    if result.returncode and not _exists(name):
        raise ValueError("shared Live Docker secret creation failed")
    print(f"  ensured shared {name} (create-only)")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except (OSError, ValueError):
        # Tool errors can contain sensitive input: never echo captured stderr.
        print("shared Live materialization refused", file=sys.stderr)
        raise SystemExit(2)
