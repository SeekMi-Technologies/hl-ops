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
# The box's system python is too old for tomllib (3.11+); read the one scalar we need with sed
# instead. render.py itself runs under the app image's Python 3.12 (below).
DOMAIN="$(sed -n 's/^[[:space:]]*domain[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' "$HERE/base.toml" | head -1)"
: "${DOMAIN:=<DOMAIN>}"

# Ensure the shared embedder exists before any org stack points HL_EMBEDDING_BASE_URL at it.
# The helper is idempotent: it creates the sidecar once, then image-bumps it with deploys.
"$HERE/bin/embedder.sh" "$IMAGE_TAG"

# Refresh secrets (a config/secret edit may have changed them; no-op if unchanged in effect).
"$HERE/bin/secrets.sh" org "$ORG"

echo "deploying $ORG @ $IMAGE_TAG"
# Tell render.py which secrets actually exist so it never references a skipped (blank/optional)
# one — an external secret that isn't present makes `docker stack deploy` fail "secret not found".
PRESENT_SECRETS="$(docker secret ls --format '{{.Name}}' | paste -sd, -)"
# render.py needs Python 3.11+ (tomllib); the box has 3.6, so run it inside the app image (3.12).
# Mount the hl-ops root read-only at /ops for base.toml + orgs/<org>/config.toml. cd to $HERE so
# the compose's relative `./bin/hl-entry.sh` config path resolves on the HOST at deploy time.
cd "$HERE"
docker run --rm -e HL_PRESENT_SECRETS="$PRESENT_SECRETS" -v "$HERE":/ops:ro -w /ops \
  --entrypoint python3 "$IMAGE_TAG" bin/render.py "$ORG" "$IMAGE_TAG" \
  | docker stack deploy --with-registry-auth --detach=false --prune -c - "$ORG"

# Smoke: readiness must include the org's operational Postgres connection. /healthz is
# dependency-free liveness and can stay green while every authenticated route is blocked.
url="https://${ORG}.hl.${DOMAIN}/readyz"
echo "smoke: $url"
for i in $(seq 1 30); do
  if curl -fsS --max-time 5 "$url" >/dev/null 2>&1; then echo "healthy"; exit 0; fi
  sleep 5
done
echo "FAILED: $url never returned 200 (old task kept by swarm)" >&2
exit 1
