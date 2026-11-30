"""Set ONE per-org secret in orgs/<org>/secrets.enc without ever writing plaintext to disk.

Runs on the fleet manager (Python 3.6, sops on PATH). The age private key, the new value and
the decrypted dotenv document stay in process memory; the only file written is SOPS ciphertext.

Contract:
  - the key must be one of the per-org secret slots render.py mounts (ORG_SECRETS);
  - the target org document must already exist and carry the provisioning quartet, so this
    can never bootstrap an org by accident (provision.sh owns that);
  - an existing DIFFERENT value is only replaced when the payload says overwrite=true.
"""
import base64
import json
import os
import re
import subprocess
import sys
from pathlib import Path


class SetError(RuntimeError):
    """A fail-closed validation or SOPS error."""


ORG_RE = re.compile(r"^[a-z][a-z0-9]{1,31}$")
# Slots an operator may set after provisioning. jwt/pg/admin are minted by provision.sh and
# deliberately NOT settable here — rotating them is a database-affecting operation.
SETTABLE = (
    "realtime_api_key",
    "twilio_auth_token",
    "phone_sip_webhook_secret",
    "participation_api_key",
    "feishu_app_secret",
    "feishu_encrypt_key",
    "feishu_verification_token",
    "wa_bridge_token",
    "slack_client_id",
    "slack_client_secret",
    "exa_api_key",
    "resource_secret_key",
)
REQUIRED = ("jwt_secret", "pg_password", "admin_email", "admin_password")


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


def _is_fernet_key(value):
    try:
        return len(value) == 44 and len(base64.urlsafe_b64decode(value.encode())) == 32
    except (ValueError, TypeError):
        return False


def validate(payload):
    org = str(payload.get("org", ""))
    key = str(payload.get("key", ""))
    value = payload.get("value", "")
    if not ORG_RE.match(org):
        raise SetError("org slug is malformed")
    if key not in SETTABLE:
        raise SetError("'{}' is not a settable per-org secret".format(key))
    if not isinstance(value, str) or not value:
        raise SetError("an empty value cannot be stored")
    if any(c.isspace() for c in value) or len(value) > 4096:
        raise SetError("the value contains whitespace or is too long")
    if key == "resource_secret_key" and not _is_fernet_key(value):
        raise SetError("resource_secret_key must be 32 random bytes, urlsafe base64 (44 chars)")
    if not str(payload.get("sops_age_key", "")).startswith("AGE-SECRET-KEY-"):
        raise SetError("a valid SOPS age private key is required")
    return org, key, value, bool(payload.get("overwrite", False))


def main():
    if len(sys.argv) != 4:
        raise SetError("usage: set-org-secret.py PAYLOAD IN_ENC OUT_ENC")
    payload_path, target_path, output_path = map(Path, sys.argv[1:])
    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    org, key, value, overwrite = validate(payload)
    age_key = payload["sops_age_key"]

    order, target = _parse_dotenv(_sops(
        "--decrypt", "--input-type", "dotenv", "--output-type", "dotenv",
        str(target_path), age_key=age_key,
    ))
    missing = [k for k in REQUIRED if not target.get(k)]
    if missing:
        raise SetError("{} secrets are not provisioned (missing {})".format(org, ", ".join(missing)))

    current = target.get(key, "")
    if current == value:
        print("{}: {} already holds this value".format(org, key), file=sys.stderr)
        output_path.write_bytes(target_path.read_bytes())
        output_path.chmod(0o600)
        return 0
    if current and key == "resource_secret_key":
        # Replacing it would orphan everything already encrypted under the old key.
        raise SetError("{} already has a resource_secret_key; it is create-only".format(org))
    if current and not overwrite:
        raise SetError("{} already has a different {}; refusing overwrite".format(org, key))
    target[key] = value
    if key not in order:
        order.append(key)
    plaintext = "".join("{}={}\n".format(k, target[k]) for k in order).encode()
    ciphertext = _sops(
        "--encrypt", "--filename-override", "orgs/{}/secrets.plain.env".format(org),
        "--input-type", "dotenv", "--output-type", "dotenv", "/dev/stdin",
        stdin=plaintext, age_key=age_key,
    )
    if any(target[k].encode() in ciphertext for k in (key, "jwt_secret", "pg_password", "admin_password")):
        raise SetError("SOPS output unexpectedly contains plaintext")
    output_path.write_bytes(ciphertext)
    output_path.chmod(0o600)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, SetError) as exc:
        print("org secret update refused: {}".format(exc), file=sys.stderr)
        raise SystemExit(2)
