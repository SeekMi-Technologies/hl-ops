#!/usr/bin/env python3
"""Print the docker secret an org's core mounts as its shared Live key.

    live_secret.py <org>

bin/deploy.sh asks this before rendering, so the name it creates is the one bin/render.py
will mount: both go through render._live_secret, the only reader of [deploy].live_secret /
[fleet].live_secret. Needs Python 3.11+ (tomllib), so deploy.sh runs it inside the app
image like render.py.
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import render

if __name__ == "__main__":
    if len(sys.argv) != 2 or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", sys.argv[1]):
        sys.exit("usage: live_secret.py <org>")
    print(render._live_secret(sys.argv[1]))
