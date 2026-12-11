"""Set ONE fleet-wide secret in shared/secrets.enc without ever writing plaintext to disk.

The shared twin of set-org-secret.py (same contract, same fail-closed shape). Runs on the
fleet manager (Python 3.6, sops on PATH). The age private key, the new value and the decrypted
dotenv document stay in process memory; the only file written is SOPS ciphertext.

Contract:
  - the key must be one of the shared secret slots render.py mounts (SHARED_SECRETS), minus
    realtime_api_key, which keeps its own create-only path (ensure-shared-live-secret.py);
  - the shared document must already exist and carry deepseek_api_key, so this can never
    bootstrap the fleet file by accident (README §A.8 owns that);
  - an existing DIFFERENT value is only replaced when the payload says overwrite=true.
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path


class SetError(RuntimeError):
    """A fail-closed validation or SOPS error."""


# Slots an operator may set. Mirrors render.py SHARED_SECRETS minus realtime_api_key (the
# shared Live key is create-only via ensure-shared-live-secret.py / shared-live-secret.yml).
SETTABLE = (
    "deepseek_api_key",
    "composio_api_key",
    "composio_webhook_secret",
    "langfuse_public_key",
    "langfuse_secret_key",
    "stripe_secret_key",
    "elevenlabs_api_key",
    "smtp_username",
    "smtp_password",
    "google_api_key",
    "exa_api_key",
    "google_client_id",
    "google_client_secret",
    "smtp_google_username",
    "smtp_google_password",
    "github_client_secret",
    "github_app_webhook_secret",
    "github_app_private_key",
    "github_edge_register_master_key",
)
REQUIRED = ("deepseek_api_key",)
PEM_ONE_LINE = re.compile(
    r"^-----BEGIN ((?:RSA )?PRIVATE KEY)-----(?:\\n[A-Za-z0-9+/=]+)+\\n-----END \1-----(?:\\n)?$"
)


def _sops(*args, stdin=None, age_key):
    env = {
        "HOME": os.environ.get("HOME", "/tmp"),
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "SOPS_AGE_KEY": age_key,
    }
    result = subprocess.run(  # noqa: UP022 - manager ships Python 3.6
        ["sops", *args],
        input=stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        env=env,
    )
    if result.returncode:
        detail = result.stderr.decode(errors="replace")[-500:]
        raise SetError("sops failed ({}): {}".format(result.returncode, detail))
    return result.stdout


def _parse_dotenv(raw):
    order = []
    values = {}
    for line in raw.decode().splitlines():
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise SetError("decrypted secret document contains a malformed line")
        key, value = line.split("=", 1)
        if not key or key in values:
            raise SetError("decrypted secret document has an invalid or duplicate key")
        order.append(key)
        values[key] = value
    return order, values


def validate(payload):
    key = str(payload.get("key", ""))
    value = payload.get("value", "")
    if key not in SETTABLE:
        raise SetError("'{}' is not a settable shared secret".format(key))
    if not isinstance(value, str) or not value:
        raise SetError("an empty value cannot be stored")
    if key == "github_app_private_key":
        # dotenv holds one line, so the PEM arrives with literal \n escapes (the core turns
        # them back into newlines). Its BEGIN/END labels are the only spaces allowed.
        if not PEM_ONE_LINE.match(value) or len(value) > 8192:
            raise SetError("github_app_private_key must be a PEM private key on one line with "
                           "literal \\n escapes")
    elif key == "github_edge_register_master_key" and not re.fullmatch(r"[0-9a-f]{64}", value):
        # hl-edge refuses anything but 32 bytes of hex (openssl rand -hex 32).
        raise SetError("github_edge_register_master_key must be 64 lowercase hex characters")
    elif any(c.isspace() for c in value) or len(value) > 4096:
        raise SetError("the value contains whitespace or is too long")
    if not str(payload.get("sops_age_key", "")).startswith("AGE-SECRET-KEY-"):
        raise SetError("a valid SOPS age private key is required")
    return key, value, bool(payload.get("overwrite", False))


def main():
    if len(sys.argv) != 4:
        raise SetError("usage: set-shared-secret.py PAYLOAD IN_ENC OUT_ENC")
    payload_path, target_path, output_path = map(Path, sys.argv[1:])
    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    key, value, overwrite = validate(payload)
    age_key = payload["sops_age_key"]

    order, target = _parse_dotenv(_sops(
        "--decrypt", "--input-type", "dotenv", "--output-type", "dotenv",
        str(target_path), age_key=age_key,
    ))
    missing = [k for k in REQUIRED if not target.get(k)]
    if missing:
        raise SetError("shared secrets are not set up (missing {})".format(", ".join(missing)))

    current = target.get(key, "")
    if current == value:
        print("shared: {} already holds this value".format(key), file=sys.stderr)
        output_path.write_bytes(target_path.read_bytes())
        output_path.chmod(0o600)
        return 0
    if current and not overwrite:
        raise SetError("shared already has a different {}; refusing overwrite".format(key))
    target[key] = value
    if key not in order:
        order.append(key)
    plaintext = "".join("{}={}\n".format(k, target[k]) for k in order).encode()
    ciphertext = _sops(
        "--encrypt", "--filename-override", "shared/secrets.plain.env",
        "--input-type", "dotenv", "--output-type", "dotenv", "/dev/stdin",
        stdin=plaintext, age_key=age_key,
    )
    if any(target[k].encode() in ciphertext for k in (key, "deepseek_api_key") if target.get(k)):
        raise SetError("SOPS output unexpectedly contains plaintext")
    output_path.write_bytes(ciphertext)
    output_path.chmod(0o600)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, SetError) as exc:
        print("shared secret update refused: {}".format(exc), file=sys.stderr)
        raise SystemExit(2)
