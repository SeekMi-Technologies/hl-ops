#!/usr/bin/env python3
"""Render MANY orgs' HL_PG_* in one process. Runs INSIDE the app image.

bin/render.py renders one org and prints a whole compose spec. hl-ops only ever wants
four values out of it — where this org's database lives — and getting them used to cost
one container per org, because the box's own python3 is 3.6 and render.py needs tomllib.

The container is the expensive part: ~30s cold on the manager, which is what made a
fleet-wide survey take half an hour. Starting python fifteen more times inside ONE
container costs milliseconds. So the loop belongs here.

    _render_pg_env.py <image> <org>...

    #org=acme
    HL_PG_HOST=shared-postgres-pgvector
    ...
    #org=iris
    #error=iris: <reason>

Blocked per org so a caller can tell whose values are whose, and which org failed
without losing the ones that worked.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

KEYS = ("HL_PG_HOST", "HL_PG_PORT", "HL_PG_DBNAME", "HL_PG_USER")


def main() -> int:
    if len(sys.argv) < 3:
        print("usage: _render_pg_env.py <image> <org>...", file=sys.stderr)
        return 2
    image, orgs = sys.argv[1], sys.argv[2:]
    render = str(Path(__file__).resolve().parent / "render.py")
    for org in orgs:
        print(f"#org={org}")
        done = subprocess.run(
            [sys.executable, render, org, image], capture_output=True, text=True,
        )
        if done.returncode != 0:
            # One org's broken config must not cost the other fourteen their answers.
            reason = (done.stderr or "render failed").strip().splitlines()
            print(f"#error={org}: {reason[-1][:200] if reason else 'render failed'}")
            continue
        try:
            env = json.loads(done.stdout)["services"]["core"]["environment"]
            for key in KEYS:
                print(f"{key}={env[key]}")
        except (ValueError, KeyError) as exc:
            print(f"#error={org}: unexpected spec shape ({type(exc).__name__})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
