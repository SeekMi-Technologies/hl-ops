#!/usr/bin/env bash
# Routine (re)deploy of one org's stack — the hot path CD runs on every image bump or
# config edit. Assumes the org is already provisioned (DB + secrets exist). Idempotent:
# `docker stack deploy` does a rolling update, keeping the old task if the new one fails.
#
#   deploy.sh <org> <image_tag>
# e.g. deploy.sh acme ghcr.io/seekmi-technologies/hidden-layer:acme-<sha>
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ORG="${1:?usage: deploy.sh <org> <image_tag>}"
IMAGE_TAG="${2:?usage: deploy.sh <org> <image_tag>}"
DOMAIN="$(python3 - "$HERE/base.toml" <<'PY'
import sys, tomllib
print(tomllib.load(open(sys.argv[1],'rb')).get("fleet",{}).get("domain","<DOMAIN>"))
PY
)"

# Refresh secrets (a config/secret edit may have changed them; no-op if unchanged in effect).
"$HERE/bin/secrets.sh" org "$ORG"

echo "deploying $ORG @ $IMAGE_TAG"
python3 "$HERE/bin/render.py" "$ORG" "$IMAGE_TAG" \
  | docker stack deploy --with-registry-auth --prune -c - "$ORG"

# Smoke: the console /healthz must answer after the rolling update converges.
url="https://${ORG}.hl.${DOMAIN}/healthz"
echo "smoke: $url"
for i in $(seq 1 30); do
  if curl -fsS --max-time 5 "$url" >/dev/null 2>&1; then echo "healthy"; exit 0; fi
  sleep 5
done
echo "FAILED: $url never returned 200 (old task kept by swarm)" >&2
exit 1
