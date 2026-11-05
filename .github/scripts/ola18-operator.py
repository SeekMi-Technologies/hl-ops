"""Provision only the explicitly approved independent OLA-18 acceptance org."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import importlib.util
import io
import json
import logging
import os
import re
import sys
import tempfile
import urllib.request
from pathlib import Path

TARGET = "ola18test"
IMAGE_RE = r"ghcr\.io/seekmi-technologies/hidden-layer@sha256:[a-f0-9]{64}"
APPROVED_BUILD = "57c3b2a8e810a7addae67452109130dd0363b31c"
APPROVED_IMAGE = "ghcr.io/seekmi-technologies/hidden-layer@sha256:1b98f667919e2c1414de8b30e37bfb98006bea215a68247265bf89745b633625"


class Redacted(io.TextIOBase):
    def __init__(self, output, values):
        self.output, self.values, self.pending = output, sorted(
            (v for v in values if v), key=len, reverse=True), ""

    def write(self, value):
        self.pending += value
        while "\n" in self.pending:
            line, self.pending = self.pending.split("\n", 1)
            self._emit(line + "\n")
        return len(value)

    def _emit(self, value):
        for secret in self.values:
            value = value.replace(secret, "[redacted]")
        self.output.write(value)
        self.output.flush()

    def flush(self):
        self.output.flush()

    def finish(self):
        if self.pending:
            self._emit(self.pending)
            self.pending = ""


def validate(mode, image, build):
    if mode not in ("preflight", "provision"):
        raise ValueError("unsupported OLA-18 operator mode")
    if mode == "provision" and (not re.fullmatch(IMAGE_RE, image) or
            not re.fullmatch(r"[a-f0-9]{40}", build)):
        raise ValueError("immutable image and full build SHA required")
    if mode == "provision" and (image != APPROVED_IMAGE or build != APPROVED_BUILD):
        raise ValueError("only the reviewed OLA-18 candidate may be provisioned")


def capacity(cfg, root, common):
    sys.path.insert(0, str(root / "bin"))
    import render
    problem = render.pg_budget(root)
    if problem:
        raise RuntimeError(problem)
    pg = common.command(["psql","-At","-d",cfg.pg_admin_url,"-v","ON_ERROR_STOP=1","-c",
        "SELECT current_setting('max_connections')::int, (SELECT count(*) FROM pg_stat_activity);"])
    maximum, used = (int(v) for v in pg.strip().split("|"))
    if maximum-used < 32:
        raise RuntimeError("insufficient live Postgres connection headroom")
    if not cfg.node_ssh_key_path:
        raise RuntimeError("worker diagnostics key unavailable")
    ids = common.command(["docker", "node", "ls", "-q"]).split()
    nodes = json.loads(common.command(["docker", "node", "inspect", *ids]))
    sandbox_nodes = set(common.command(["docker","service","ps","--filter",
        "desired-state=running","--format","{{.Node}}","sandbox_core"]).splitlines())
    safe = []
    for node in nodes:
        if (node["Spec"].get("Role") != "worker" or
                node["Spec"].get("Availability") != "active" or
                node["Status"].get("State") != "ready" or
                node["Spec"].get("Labels", {}).get("landlock") != "true"):
            continue
        raw = common.command(["ssh", "-n", "-i", str(cfg.node_ssh_key_path), "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=accept-new",
            "-o", "UserKnownHostsFile="+str(cfg.node_known_hosts_path),
            cfg.node_ssh_user+"@"+node["Status"]["Addr"],
            "df -Pk /var/lib/docker | tail -1; free -m | head -2"])
        lines = raw.splitlines()
        disk_kb = int(lines[0].split()[3])
        available_mb = int(next(l for l in lines if l.startswith("Mem:")).split()[-1])
        row = {"hostname":node["Description"]["Hostname"],
               "available_mb":available_mb, "disk_available_kb":disk_kb}
        print("OLA18_CAPACITY "+json.dumps(row),flush=True)
        if (available_mb >= 2048 and disk_kb >= 3*1024*1024 and
                row["hostname"] not in sandbox_nodes):
            safe.append(row["hostname"])
    if not safe:
        raise RuntimeError("no eligible worker has the required headroom")
    return safe


def guard_shared(root, env, common):
    # Narrow only this disposable bundle; never edit the running fleet-bot clone.
    embedder = root / "bin/embedder.sh"
    original = embedder.read_text().split("\n", 1)[1]
    embedder.write_text('''#!/usr/bin/env bash
docker() {
  case "${1:-} ${2:-}" in
    'network inspect'|'service inspect'|'node ls') command docker "$@" ;;
    *) echo "OLA-18 refuses shared embedder mutation" >&2; return 1 ;;
  esac
}
''' + original)
    secrets = root / "bin/secrets.sh"
    (root / "bin/secrets.canonical.sh").write_text(secrets.read_text())
    secrets.write_text('''#!/usr/bin/env bash
set -euo pipefail
case "${1:-}" in
  shared|shared-live)
    for name in deepseek_api_key realtime_api_key; do docker secret inspect "$name" >/dev/null; done
    exit 0 ;;
  org) [[ "${2:-}" == ola18test ]] || exit 2 ;;
  *) exit 2 ;;
esac
source "$(dirname "${BASH_SOURCE[0]}")/secrets.canonical.sh"
''')
    import tomllib
    fleet = tomllib.loads((root / "base.toml").read_text())["fleet"]
    common.command(["bash", str(embedder), fleet["embedder_image"]], env=env)
    common.command(["bash", str(secrets), "shared"], env=env)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("preflight", "provision"))
    parser.add_argument("image", nargs="?", default="")
    parser.add_argument("build", nargs="?", default="")
    args = parser.parse_args()
    validate(args.mode,args.image,args.build)
    # Consume the caller's registry payload before any subprocess can inherit stdin.
    registry = json.load(sys.stdin) if args.mode == "provision" else None
    if args.mode == "provision" and (not isinstance(registry,dict) or
            set(registry) != {"GHCR_USER","GHCR_TOKEN"} or
            not all(isinstance(v,str) and v for v in registry.values())):
        raise RuntimeError("per-run registry credentials required")
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0,str(root))
    from bot import config, images, provisioner
    cfg = dataclasses.replace(config.load(),repo_dir=root)
    if cfg.dry_run:
        raise RuntimeError("production operator cannot be a dry run")
    spec = importlib.util.spec_from_file_location("shared_operator_helpers",
        root / ".github/scripts/public-phone-operator.py")
    common = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(common)
    env = {**os.environ,"SOPS_AGE_KEY":cfg.age_key}
    fields = common.decrypt(root / "orgs" / TARGET / "secrets.enc",env)
    safe_nodes = capacity(cfg,root,common)
    if args.mode == "preflight":
        print("OLA18_PREFLIGHT "+json.dumps({"pg_budget_fits":True,"eligible_nodes":safe_nodes}),flush=True)
        return
    import tomllib
    org_cfg = tomllib.loads((root / "orgs" / TARGET / "config.toml").read_text())
    if org_cfg["deploy"].get("node_hostname") not in safe_nodes:
        raise RuntimeError("acceptance org must be pinned to a worker with verified headroom")
    cfg = dataclasses.replace(cfg,ghcr_user=registry["GHCR_USER"],ghcr_token=registry["GHCR_TOKEN"])
    redacted_out = Redacted(sys.stdout,[*fields.values(),cfg.age_key,cfg.ghcr_token])
    redacted_err = Redacted(sys.stderr,[*fields.values(),cfg.age_key,cfg.ghcr_token])
    with contextlib.redirect_stdout(redacted_out), contextlib.redirect_stderr(redacted_err):
        with tempfile.TemporaryDirectory(prefix="registry-",dir=root) as home:
            os.environ["HOME"] = home
            os.environ["DOCKER_CONFIG"] = str(Path(home) / ".docker")
            logging.basicConfig(level=logging.INFO,stream=sys.stdout)
            print("OLA18_STAGE image_verification",flush=True)
            asyncio.run(images.verify_pullable(cfg,args.image))
            common.command(["docker","pull",args.image])
            actual = common.command(["docker","run","--rm","--entrypoint","python",args.image,
                "-c","import os; print(os.environ['HL_BUILD_SHA'])"]).strip()
            if actual != args.build:
                raise RuntimeError("image build does not match reviewed code")
            before = common.service_versions()
            common.OWNERSHIP_DIR = Path("/opt/hl-fleet/ola18/ownership")
            try:
                print("OLA18_STAGE ownership_guard",flush=True)
                common.ownership_guard(cfg,root,TARGET,args.image,fields)
                print("OLA18_STAGE shared_guard",flush=True)
                guard_shared(root,env,common)
                print("OLA18_STAGE provision",flush=True)
                asyncio.run(provisioner.provision(cfg,TARGET,args.image,
                    lambda stage:print("stage="+stage,flush=True)))
                common.verify_tasks(TARGET+"_core",args.image)
                common.command(["psql","-d",cfg.pg_admin_url,"-v","ON_ERROR_STOP=1","-c",
                    'REVOKE CONNECT ON DATABASE "hl_ola18test" FROM PUBLIC;'],
                    env={**os.environ,"PGCONNECT_TIMEOUT":"10"})
                for path in ("readyz","version"):
                    req = urllib.request.Request("https://ola18test.stevin.app/"+path,
                        headers={"User-Agent":"Mozilla/5.0"})
                    with urllib.request.urlopen(req,timeout=15) as response:
                        data = json.load(response)
                    if path == "version" and data.get("build") != args.build:
                        raise RuntimeError("public version does not match candidate")
                print("OLA18_PROVISIONED "+json.dumps({"org":TARGET,"build":args.build,
                    "image":args.image,"public_url":"https://ola18test.stevin.app"}),flush=True)
            finally:
                common.preserve_others(before,{TARGET+"_core"})
        redacted_out.finish()
        redacted_err.finish()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("OLA18_PROVISION_FAILED "+type(exc).__name__,file=sys.stderr)
        sys.exit(2)
