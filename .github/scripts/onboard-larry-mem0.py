#!/usr/bin/env python3
"""Provision only the two reviewed Larry experiments through existing fleet modules."""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

import tomllib

log = logging.getLogger("larry.mem0.onboard")


def command(args: list[str], **kwargs) -> str:
    result = subprocess.run(args, capture_output=True, text=True, check=False, **kwargs)
    if result.returncode:
        raise RuntimeError(f"{args[0]} failed (exit {result.returncode})")
    return result.stdout


def secret_fields(path: Path, env: dict[str, str]) -> dict[str, str]:
    text = command(["sops", "--decrypt", "--input-type", "dotenv",
                    "--output-type", "dotenv", str(path)], env=env)
    return dict(line.split("=", 1) for line in text.splitlines()
                if "=" in line and not line.startswith("#"))


def guard_shared_infrastructure(root: Path, env: dict[str, str]) -> None:
    """Keep the canonical no-op logic, but deny shared Docker mutations in this bundle."""
    embedder = root / "bin/embedder.sh"
    marker = "# Larry experiments: shared infrastructure is read-only."
    if marker not in embedder.read_text():
        original = embedder.read_text().split("\n", 1)[1]
        embedder.write_text("#!/usr/bin/env bash\n" + marker + "\n" + '''
docker() {
  case "${1:-} ${2:-}" in
    'network inspect'|'service inspect'|'node ls') command docker "$@" ;;
    *) echo "Refusing shared embedder mutation: ${1:-} ${2:-}" >&2; return 1 ;;
  esac
}
''' + original)
    secrets = root / "bin/secrets.sh"
    canonical = root / "bin/secrets.canonical.sh"
    if marker not in secrets.read_text():
        canonical.write_text(secrets.read_text())
        secrets.write_text("#!/usr/bin/env bash\n" + marker + "\n" + '''
set -euo pipefail
if [[ "${1:-}" == shared ]]; then
  docker() {
    case "${1:-} ${2:-}" in
      'secret inspect') command docker "$@" ;;
      *) echo "Refusing shared secret mutation: ${1:-} ${2:-}" >&2; return 1 ;;
    esac
  }
fi
source "$(dirname "${BASH_SOURCE[0]}")/secrets.canonical.sh"
''')
    # Execute the real canonical fingerprint and secret-presence checks before DB writes.
    # The guards remain in the isolated bundle during provision, closing the drift gap.
    base = tomllib.loads((root / "base.toml").read_text())
    log.info("%s", command(["bash", str(embedder), base["fleet"]["embedder_image"]],
                              env=env).strip())
    log.info("%s", command(["bash", str(secrets), "shared"], env=env).strip())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "provision"))
    parser.add_argument("org")
    parser.add_argument("image")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    manifest = json.loads((root / ".github/scripts/larry-mem0-targets.json").read_text())
    if not manifest.get("approved_live_baseline"):
        raise SystemExit("The corrected Larry Live baseline is not approved yet")
    targets = {row["org"]: row for row in manifest["candidates"]}
    if args.org not in targets:
        raise SystemExit("This operation is restricted to the reviewed Larry experiments")
    if not re.fullmatch(r"ghcr\.io/seekmi-technologies/hidden-layer@sha256:[a-f0-9]{64}", args.image):
        raise SystemExit("An immutable upstream image digest is required")
    target = targets[args.org]
    if not re.fullmatch(r"[a-f0-9]{40}", target["build_sha"]):
        raise SystemExit("The reviewed build SHA is missing")

    sys.path.insert(0, str(root))
    from bot import config, images, provisioner

    cfg = dataclasses.replace(config.load(), repo_dir=root)
    if cfg.dry_run:
        raise SystemExit("Refusing a dry-run fleet configuration for production onboarding")
    env = {**os.environ, "SOPS_AGE_KEY": cfg.age_key}
    enc = root / "orgs" / args.org / "secrets.enc"
    fields = secret_fields(enc, env)
    for key in ("jwt_secret", "pg_password", "admin_password"):
        if not fields.get(key) or fields[key] == "REPLACE":
            raise SystemExit(f"Missing generated {key}")
    if fields.get("admin_email") != manifest["admin_email"]:
        raise SystemExit("Unexpected administrator identity")
    for other in targets:
        if other != args.org:
            peer = secret_fields(root / "orgs" / other / "secrets.enc", env)
            if any(fields[key] == peer[key] for key in ("jwt_secret", "pg_password")):
                raise SystemExit("The experiments must have distinct JWT and database secrets")

    if args.mode == "prepare":
        source = secret_fields(root / "orgs/larry1/secrets.enc", env)
        # Existing Larry credentials stay inside the fleet operator container. Only
        # ciphertext returns to GitHub; the new JWT, DB and admin passwords stay unique.
        for key in ("realtime_api_key", "twilio_auth_token"):
            if not fields.get(key):
                if not source.get(key):
                    raise SystemExit(f"Larry Live source lacks {key}")
                fields[key] = source[key]
        plain = "".join(f"{key}={value}\n" for key, value in fields.items())
        cipher = command(["sops", "--encrypt", "--filename-override",
                          f"orgs/{args.org}/secrets.plain.env", "--input-type", "dotenv",
                          "--output-type", "dotenv", "/dev/stdin"],
                         input=plain, env=env, cwd=root)
        enc.write_text(cipher)
        sys.stdout.write(cipher)
        return

    registry = json.loads(sys.stdin.read(16385))
    if set(registry) != {"GHCR_USER", "GHCR_TOKEN"} or any(
        not isinstance(value, str) or not value for value in registry.values()
    ):
        raise SystemExit("Complete per-run registry credentials are required")
    cfg = dataclasses.replace(cfg, ghcr_user=registry["GHCR_USER"],
                              ghcr_token=registry["GHCR_TOKEN"])
    # Keep Docker login state inside this one process's temporary HOME. The canonical
    # subprocess runner propagates HOME, so stack registry auth uses the same scoped login.
    with tempfile.TemporaryDirectory(prefix="larry-registry-", dir=root) as registry_home:
        os.environ["HOME"] = registry_home
        os.environ["DOCKER_CONFIG"] = str(Path(registry_home) / ".docker")
        logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                            format="%(levelname)s %(message)s")
        asyncio.run(images.verify_pullable(cfg, args.image))
        command(["docker", "pull", args.image])
        actual_sha = command(["docker", "run", "--rm", "--entrypoint", "python3",
                              args.image, "-c", "import os; print(os.environ['HL_BUILD_SHA'])"]).strip()
        mem0 = command(["docker", "run", "--rm", "--entrypoint", "python3", args.image,
                        "-c", "from importlib.metadata import version; print(version('mem0ai'))"]).strip()
        if actual_sha != target["build_sha"] or mem0 != target["mem0ai"]:
            raise SystemExit("Image build SHA or installed mem0ai differs from the reviewed target")
        inspected = subprocess.run(["docker", "service", "inspect", "--format",
                                    "{{.Spec.TaskTemplate.ContainerSpec.Image}}", f"{args.org}_core"],
                                   capture_output=True, text=True, check=False)
        if inspected.returncode == 0 and inspected.stdout.strip() != args.image:
            raise SystemExit("An unexpected service already occupies this new org")
        log.info("Verified %s build=%s mem0ai=%s", args.org, actual_sha, mem0)
        guard_shared_infrastructure(root, env)
        asyncio.run(provisioner.provision(cfg, args.org, args.image,
                                         lambda stage: log.info("stage=%s", stage)))
        # provision.sh's legacy add-admin step is not authoritative on failure. Check
        # its real persisted contract, person(email, role), with this org's scoped role.
        email_sql = manifest["admin_email"].replace("'", "''")
        role = command(["psql", "-h", cfg.pg_host, "-p", cfg.pg_port, "-U", args.org,
                        "-d", f"hl_{args.org}", "-At", "-v", "ON_ERROR_STOP=1", "-c",
                        f"SELECT role FROM person WHERE email='{email_sql}';"],
                       env={**os.environ, "PGPASSWORD": fields["pg_password"]}).strip()
        if role != "owner":
            raise SystemExit("First administrator was not bootstrapped as owner")
        request = urllib.request.Request(
            f"https://{args.org}.hl.{cfg.domain}/readyz", headers={"User-Agent": "curl/8.0"}
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            if response.status != 200:
                raise SystemExit("Readiness verification failed")
        version_url = f"https://{args.org}.hl.{cfg.domain}/version"
        request = urllib.request.Request(version_url, headers={"User-Agent": "curl/8.0"})
        with urllib.request.urlopen(request, timeout=30) as response:
            version = json.load(response)
        if version.get("build") != target["build_sha"]:
            raise SystemExit("Public /version does not report the reviewed build SHA")
        log.info("Public version=%s", json.dumps(version, sort_keys=True))


if __name__ == "__main__":
    main()
