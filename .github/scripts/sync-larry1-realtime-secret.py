"""Copy only MARK12's Realtime provider key into LARRY1's SOPS document.

The age private key and both decrypted dotenv documents stay in process memory.  The
only file this program writes is SOPS ciphertext.  This is deliberately hard-coded to
the MARK12 -> LARRY1 pre-production transition; it is not a general cross-tenant secret
copy primitive.
"""
import json
import os
import subprocess
import sys
from pathlib import Path


class SyncError(RuntimeError):
    """A fail-closed validation or SOPS error."""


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
        raise SyncError(f"sops failed ({result.returncode}): {detail}")
    return result.stdout


def _parse_dotenv(raw):
    order = []
    values = {}
    for line in raw.decode().splitlines():
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise SyncError("decrypted secret document contains a malformed line")
        key, value = line.split("=", 1)
        if not key or key in values:
            raise SyncError("decrypted secret document has an invalid or duplicate key")
        order.append(key)
        values[key] = value
    return order, values


def _required(values, keys, label):
    missing = [key for key in keys if not values.get(key)]
    if missing:
        raise SyncError(f"{label} is missing required fields: {', '.join(missing)}")


def main():
    if len(sys.argv) != 5:
        raise SyncError(
            "usage: sync-larry1-realtime-secret.py PAYLOAD MARK12_ENC LARRY1_ENC OUT_ENC"
        )
    payload_path, source_path, target_path, output_path = map(Path, sys.argv[1:])
    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    if payload.get("source_org") != "mark12" or payload.get("target_org") != "larry1":
        raise SyncError("this operation is restricted to MARK12 -> LARRY1")
    age_key = str(payload.get("sops_age_key", ""))
    if not age_key.startswith("AGE-SECRET-KEY-"):
        raise SyncError("a valid SOPS age private key is required")

    decrypt_args = ("--decrypt", "--input-type", "dotenv", "--output-type", "dotenv")
    source_order, source = _parse_dotenv(
        _sops(*decrypt_args, str(source_path), age_key=age_key)
    )
    target_order, target = _parse_dotenv(
        _sops(*decrypt_args, str(target_path), age_key=age_key)
    )
    del source_order

    common = ("jwt_secret", "pg_password", "admin_email", "admin_password")
    _required(source, common + ("realtime_api_key",), "MARK12 secrets")
    _required(target, common, "LARRY1 secrets")
    provider_key = source["realtime_api_key"]
    if not provider_key.startswith("sk-") or len(provider_key) < 20:
        raise SyncError("MARK12 realtime_api_key does not look like an OpenAI API key")
    if any(char.isspace() for char in provider_key):
        raise SyncError("MARK12 realtime_api_key contains whitespace")
    if source["jwt_secret"] == target["jwt_secret"]:
        raise SyncError("LARRY1 jwt_secret must remain unique")
    if source["pg_password"] == target["pg_password"]:
        raise SyncError("LARRY1 pg_password must remain unique")

    current = target.get("realtime_api_key", "")
    if current and current != provider_key:
        raise SyncError("LARRY1 already has a different realtime_api_key; refusing overwrite")
    target["realtime_api_key"] = provider_key
    if "realtime_api_key" not in target_order:
        target_order.append("realtime_api_key")
    plaintext = "".join(f"{key}={target[key]}\n" for key in target_order).encode()
    ciphertext = _sops(
        "--encrypt",
        "--filename-override",
        "orgs/larry1/secrets.plain.env",
        "--input-type",
        "dotenv",
        "--output-type",
        "dotenv",
        "/dev/stdin",
        stdin=plaintext,
        age_key=age_key,
    )
    if b"realtime_api_key=sk-" in ciphertext:
        raise SyncError("SOPS output unexpectedly contains plaintext provider credentials")
    output_path.write_bytes(ciphertext)
    output_path.chmod(0o600)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, SyncError) as exc:
        print(f"LARRY1 Realtime secret sync refused: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
