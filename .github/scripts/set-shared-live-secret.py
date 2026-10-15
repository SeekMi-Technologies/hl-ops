"""Update only shared/realtime_api_key over stdin; manager Python 3.6 compatible.

The caller streams JSON over SSH. Provider value, age key and decrypted dotenv
stay in memory. Only the public SOPS policy is temporarily written to disk.
stdout contains ciphertext only, and failures never include subprocess stderr.
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


class SetError(RuntimeError):
    """A safe, non-sensitive rejection reason."""


def validate(payload):
    if not isinstance(payload, dict):
        raise SetError("invalid payload")
    if payload.get("scope") != "shared" or payload.get("key") != "realtime_api_key":
        raise SetError("only shared realtime_api_key can be updated")
    value = payload.get("value")
    if not isinstance(value, str) or not value or len(value) > 4096:
        raise SetError("a nonempty bounded value is required")
    if any(c.isspace() for c in value):
        raise SetError("value must not contain whitespace")
    if type(payload.get("overwrite")) is not bool:
        raise SetError("overwrite must be a boolean")
    age_key = payload.get("sops_age_key")
    if not isinstance(age_key, str) or not age_key.startswith("AGE-SECRET-KEY-"):
        raise SetError("a SOPS age key is required")
    for key in ("ciphertext", "sops_config"):
        if not isinstance(payload.get(key), str) or not payload[key]:
            raise SetError("encrypted document and SOPS policy are required")
    return value


def _parse(raw):
    values = {}
    for line in raw.decode().splitlines():
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise SetError("malformed shared document")
        key, value = line.split("=", 1)
        if not key or key in values:
            raise SetError("invalid or duplicate shared field")
        values[key] = value
    return values


def update(payload):
    value = validate(payload)
    cipher = payload["ciphertext"].encode()
    with tempfile.TemporaryDirectory(prefix="shared-live-") as work:
        config = Path(work) / ".sops.yaml"
        config.write_text(payload["sops_config"], encoding="utf-8")

        def sops(mode, raw):
            args = ["sops", "--config", str(config), mode,
                    "--input-type", "dotenv", "--output-type", "dotenv"]
            if mode == "--encrypt":
                args.extend(["--filename-override", "shared/secrets.plain.env"])
            args.append("/dev/stdin")
            env = {
                "HOME": os.environ.get("HOME", "/tmp"),
                "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                "SOPS_AGE_KEY": payload["sops_age_key"],
            }
            result = subprocess.run(  # noqa: UP022 - manager ships Python 3.6
                args, input=raw, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                check=False, env=env, cwd=work,
            )
            if result.returncode:
                raise SetError("SOPS operation failed")
            return result.stdout

        plain = sops("--decrypt", cipher)
        fields = _parse(plain)
        current = fields.get("realtime_api_key", "")
        if current == value:
            return cipher
        if current and not payload["overwrite"]:
            raise SetError("different shared Live value exists; refusing overwrite")
        # Preserve all unrelated lines, comments, field order, and optional empties.
        lines = plain.decode().splitlines(keepends=True)
        replacement = f"realtime_api_key={value}\n"
        if "realtime_api_key" in fields:
            lines = [replacement if line.startswith("realtime_api_key=") else line
                     for line in lines]
        else:
            if lines and not lines[-1].endswith("\n"):
                lines[-1] += "\n"
            lines.append(replacement)
        expected = "".join(lines).encode()
        output = sops("--encrypt", expected)
        if not output or value.encode() in output:
            raise SetError("SOPS did not return safe ciphertext")
        if sops("--decrypt", output) != expected:
            raise SetError("encrypted document verification failed")
        return output


def main():
    payload = json.load(sys.stdin)
    sys.stdout.buffer.write(update(payload))


if __name__ == "__main__":
    try:
        main()
    except SetError as exc:
        print(f"shared Live update refused: {exc}", file=sys.stderr)
        raise SystemExit(2)
    except (OSError, ValueError):
        print("shared Live update refused: invalid input or operation", file=sys.stderr)
        raise SystemExit(2)
