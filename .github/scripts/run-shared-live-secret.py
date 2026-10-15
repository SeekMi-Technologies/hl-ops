"""Runner transport: SSH stdin carries sensitive data; only ciphertext is saved."""
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path


def main():
    value = os.environ.get("REALTIME_API_KEY", "")
    if not value:
        raise ValueError("REALTIME_API_KEY is empty or missing")
    overwrite = os.environ.get("OVERWRITE", "false")
    if overwrite not in ("true", "false"):
        raise ValueError("invalid overwrite option")
    target = Path("shared/secrets.enc")
    payload = {
        "scope": "shared", "key": "realtime_api_key", "value": value,
        "overwrite": overwrite == "true",
        "sops_age_key": os.environ.get("SOPS_AGE_KEY", ""),
        "ciphertext": target.read_text(encoding="utf-8"),
        "sops_config": Path(".sops.yaml").read_text(encoding="utf-8"),
    }
    source = Path(".github/scripts/set-shared-live-secret.py").read_text(encoding="utf-8")
    host = "{}@{}".format(os.environ["SSH_USER"], os.environ["SSH_HOST"])
    if host.startswith("-") or any(c.isspace() for c in host):
        raise ValueError("invalid SSH destination")
    # The remote command contains trusted repository code, never credential values.
    # No payload archive or JSON file is created on either side of SSH.
    result = subprocess.run(  # noqa: UP022 - use the same syntax on both hosts
        ["ssh", "-o", "StrictHostKeyChecking=accept-new", "-o", "BatchMode=yes",
         "-o", "ConnectTimeout=15", host, "python3 -c " + shlex.quote(source)],
        input=json.dumps(payload).encode(), stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, check=False, timeout=90,
        env={k: v for k, v in os.environ.items()
             if k not in ("REALTIME_API_KEY", "SOPS_AGE_KEY", "SSH_KEY")},
    )
    if result.returncode or not result.stdout or value.encode() in result.stdout:
        raise ValueError("manager rejected shared Live update")
    # The next file is also ciphertext; replace only after a complete successful SSH.
    next_path = Path("shared/secrets.enc.next")
    next_path.write_bytes(result.stdout)
    next_path.chmod(0o600)
    next_path.replace(target)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.TimeoutExpired):
        print("shared Live update failed; no deployment performed", file=sys.stderr)
        raise SystemExit(2)
