"""Create only the shared Live Docker secret. Compatible with manager Python 3.6.

No plaintext files, rotation, or operations on unrelated shared secrets. Existing
secrets are immutable and stay unchanged even when currently unused.

    ensure-shared-live-secret.py [<org>]

With an org, the secret is the one that org is configured to mount: [deploy].live_secret
in its config.toml, else base.toml [fleet].live_secret, else the bare name. A versioned
name (realtime_api_key_<version>) is how a replacement value reaches the fleet: it is
created once from the current ciphertext and never changed afterwards. bin/render.py
resolves the same two keys with tomllib and refuses to deploy if they disagree.
"""
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIELD = "realtime_api_key"
_NAME = re.compile(r"realtime_api_key(_[a-z0-9]+)?$")
_SECTION = re.compile(r"\[([A-Za-z0-9_.-]+)\]\s*(#.*)?$")
_SETTING = re.compile(r"live_secret\s*=\s*\"([^\"]*)\"\s*(#.*)?$")


def _setting(path, section):
    """`live_secret = "..."` under one TOML table, or None. The manager has no tomllib."""
    if not path.exists():
        return None
    current = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        table = _SECTION.match(line)
        if table:
            current = table.group(1)
            continue
        if current != section or not line.startswith("live_secret"):
            continue
        found = _SETTING.match(line)
        if not found:
            raise ValueError("unreadable live_secret setting")
        return found.group(1)
    return None


def _name(org):
    name = None
    if org is not None:
        if not re.match(r"[a-z0-9][a-z0-9-]*$", org):
            raise ValueError("bad org")
        name = _setting(ROOT / "orgs" / org / "config.toml", "deploy")
    if name is None:
        name = _setting(ROOT / "base.toml", "fleet")
    if name is None:
        name = FIELD
    if not _NAME.match(name):
        raise ValueError("bad live_secret name")
    return name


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
    name = _name(argv[0] if argv else None)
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
