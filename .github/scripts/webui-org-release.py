#!/usr/bin/env python3
"""Checks and the config edit behind .github/workflows/webui-org-release.yml.

stevin-webui dispatches `webui-org-release` after a push to its org/<org> branch has passed
its checks and pushed an image. Everything in the payload is untrusted until checked here:

  validate  sender, payload shape, and that the org is configured with the sidecar enabled.
            A missing org is refused; it never means "the fleet".
  source    the run and branch as GitHub reports them: the run must be stevin-webui's image
            workflow on a push to org/<org> at that SHA. A SHA that is no longer the branch
            head is superseded (a later push owns the org), not an error.
  pin       write [deploy].webui_image in orgs/<org>/config.toml, and nothing else.

`validate` and `source` print key=value lines for $GITHUB_OUTPUT.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tomllib
from pathlib import Path

WEBUI_REPO = "SeekMi-Technologies/stevin-webui"
WEBUI_WORKFLOW = ".github/workflows/image.yml"
IMAGE_REPO = "ghcr.io/seekmi-technologies/stevin-webui"
ORG_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
PAYLOAD_KEYS = {"org", "ref", "sha", "digest", "run_id"}


class Refused(Exception):
    pass


def _load(path: Path) -> dict:
    with path.open("rb") as fh:
        return tomllib.load(fh)


def image_ref(org: str, sha: str, digest: str) -> str:
    return f"{IMAGE_REPO}:org-{org}-{sha[:7]}@{digest}"


def validate(payload: object, sender: str, allowed_senders: list[str], root: Path) -> dict[str, str]:
    if not allowed_senders:
        raise Refused("no allowed senders configured")
    if sender not in allowed_senders:
        raise Refused(f"sender '{sender}' may not release a webui")
    if not isinstance(payload, dict):
        raise Refused("payload is not an object")
    if set(payload) != PAYLOAD_KEYS:
        raise Refused(f"payload must have exactly {sorted(PAYLOAD_KEYS)}, got {sorted(payload)}")
    if not all(isinstance(v, str) for v in payload.values()):
        raise Refused("payload values must be strings")
    org, ref, sha, digest, run_id = (payload[k] for k in ("org", "ref", "sha", "digest", "run_id"))
    if not ORG_RE.fullmatch(org):
        raise Refused(f"bad or missing org '{org}'")
    if ref != f"refs/heads/org/{org}":
        raise Refused(f"ref '{ref}' is not refs/heads/org/{org}")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise Refused(f"sha '{sha}' is not a full commit SHA")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise Refused(f"digest '{digest}' is not sha256:<64 hex>")
    if not re.fullmatch(r"[1-9][0-9]*", run_id):
        raise Refused(f"bad run id '{run_id}'")

    cfg = root / "orgs" / org / "config.toml"
    if not cfg.is_file():
        raise Refused(f"org '{org}' is not configured (no orgs/{org}/config.toml)")
    deploy = _load(cfg).get("deploy", {})
    fleet = _load(root / "base.toml").get("fleet", {})
    if deploy.get("webui", fleet.get("webui", False)) is not True:
        raise Refused(f"org '{org}' does not run the webui sidecar")
    return {
        "org": org,
        "sha": sha,
        "run_id": run_id,
        "digest": digest,
        "tag": f"{IMAGE_REPO}:org-{org}-{sha[:7]}",
        "image": image_ref(org, sha, digest),
    }


def source(run: object, branch: object, org: str, sha: str) -> bool:
    """True when superseded. Raises unless the run is the build this payload claims."""
    if not isinstance(run, dict) or not isinstance(branch, dict):
        raise Refused("could not read the source run or branch")
    want = {
        "repository": WEBUI_REPO,
        "path": WEBUI_WORKFLOW,
        "event": "push",
        "head_branch": f"org/{org}",
        "head_sha": sha,
    }
    got = {
        "repository": (run.get("repository") or {}).get("full_name"),
        "path": run.get("path"),
        "event": run.get("event"),
        "head_branch": run.get("head_branch"),
        "head_sha": run.get("head_sha"),
    }
    for key, value in want.items():
        if got[key] != value:
            raise Refused(f"source run {key} is '{got[key]}', want '{value}'")
    if branch.get("name") != f"org/{org}":
        raise Refused(f"branch is '{branch.get('name')}', want 'org/{org}'")
    head = (branch.get("commit") or {}).get("sha")
    if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head):
        raise Refused("could not read the branch head")
    # Superseded first: stevin-webui cancels an org branch's older run on a newer push, so a
    # cancelled run whose SHA is no longer the head is expected, not a failure.
    if head != sha:
        return True
    # The dispatching job is part of the run, so it is still in progress on the first delivery.
    if run.get("status") != "in_progress" and run.get("conclusion") != "success":
        raise Refused(f"source run is {run.get('status')}/{run.get('conclusion')}, not a passing build")
    return False


def pin(root: Path, org: str, image: str) -> bool:
    """Set [deploy].webui_image for one org. Returns False when it already says so."""
    if not re.fullmatch(re.escape(IMAGE_REPO) + rf":org-{re.escape(org)}-[0-9a-f]{{7}}@sha256:[0-9a-f]{{64}}", image):
        raise Refused(f"refusing to pin '{image}' for {org}")
    cfg = root / "orgs" / org / "config.toml"
    text = cfg.read_text(encoding="utf-8")
    before = tomllib.loads(text)
    line = f'webui_image = "{image}"'
    lines = text.splitlines()
    section, header, found = None, None, None
    for i, raw in enumerate(lines):
        stripped = raw.strip()
        if stripped.startswith("["):
            section = stripped
            if stripped == "[deploy]":
                header = i
        elif section == "[deploy]" and re.match(r"webui_image\s*=", stripped):
            found = i
    if found is not None:
        lines[found] = line
    elif header is not None:
        lines.insert(header + 1, line)
    else:
        lines += ["", "[deploy]", line]
    new = "\n".join(lines) + "\n"
    after = tomllib.loads(new)
    expected = {**before, "deploy": {**before.get("deploy", {}), "webui_image": image}}
    if after != expected:
        raise Refused(f"rewriting orgs/{org}/config.toml would change more than the pin")
    if new == text:
        return False
    cfg.write_text(new, encoding="utf-8")
    return True


def main(argv: list[str]) -> int:
    root = Path(os.environ.get("HL_OPS_ROOT", "."))
    try:
        if argv[1:] == ["validate"]:
            out = validate(
                json.loads(os.environ["PAYLOAD"] or "null"),
                os.environ["SENDER"],
                os.environ["ALLOWED_SENDERS"].split(),
                root,
            )
            print("\n".join(f"{k}={v}" for k, v in out.items()))
        elif argv[1:] == ["source"]:
            run = json.loads(Path(os.environ["RUN_JSON"]).read_text(encoding="utf-8"))
            branch = json.loads(Path(os.environ["BRANCH_JSON"]).read_text(encoding="utf-8"))
            superseded = source(run, branch, os.environ["ORG"], os.environ["SHA"])
            if superseded:
                print(f"::notice::{os.environ['SHA'][:7]} is no longer the head of org/{os.environ['ORG']}; "
                      "a later push owns this org. Not pinning or rolling.", file=sys.stderr)
            print(f"superseded={'true' if superseded else 'false'}")
        elif argv[1:] == ["pin"]:
            changed = pin(root, os.environ["ORG"], os.environ["IMAGE"])
            print("pinned" if changed else "already pinned", file=sys.stderr)
        else:
            print("usage: webui-org-release.py validate|source|pin", file=sys.stderr)
            return 2
    except (Refused, KeyError, ValueError, OSError) as exc:
        print(f"::error::NOT DEPLOYED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
