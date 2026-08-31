#!/usr/bin/env bash
# Routine (re)deploy of one org's stack — the hot path CD runs on every image bump or
# config edit. Assumes the org is already provisioned (DB + secrets exist). Idempotent:
# `docker stack deploy` does a rolling update. The org core is rendered with
# update_config.order=start-first and failure_action=rollback plus a /readyz healthcheck
# (bin/render.py), so the old task keeps serving until the new one is healthy and swarm
# reverts by itself if it never gets there.
#
# ORDER MATTERS: schema first, then roll. `hl db-upgrade` runs as a one-shot against the
# org DB BEFORE the service is touched, so a migration that fails stops the deploy with the
# running task untouched. It also means the migration lands while the OLD code is still
# serving — which is why destructive DDL has to be split expand/migrate/contract across
# releases rather than dropping a column the live task still reads.
#
#   deploy.sh <org> <image_tag>
# e.g. deploy.sh acme ghcr.io/seekmi-technologies/hidden-layer:acme-<sha>
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ORG="${1:?usage: deploy.sh <org> <image_tag>}"
IMAGE_TAG="${2:?usage: deploy.sh <org> <image_tag>}"
ORGDIR="$HERE/orgs/$ORG"
# Same pinned dotenv store provision.sh uses: .enc has no sops-recognized extension, so sops
# would default to JSON and choke on the leading `#` comment.
SOPS_DEC="sops --decrypt --input-type dotenv --output-type dotenv"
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
SPEC="$(docker run --rm -e HL_PRESENT_SECRETS="$PRESENT_SECRETS" -v "$HERE":/ops:ro -w /ops \
  --entrypoint python3 "$IMAGE_TAG" bin/render.py "$ORG" "$IMAGE_TAG")"

# Schema BEFORE the roll. The connection details come out of the spec we just rendered
# rather than being re-derived here: render.py owns the HL_PG_* defaults (dbname hl_<org>,
# user <org>, host shared-postgres-pgvector), and a second copy of that logic in bash would
# drift the day an org overrides one. The box's python3 is 3.6 — too old for tomllib, which
# is why render.py runs in the image, but plenty for json.
pg_env="$(printf '%s' "$SPEC" | python3 -c '
import json, sys
env = json.load(sys.stdin)["services"]["core"]["environment"]
for key in ("HL_PG_HOST", "HL_PG_PORT", "HL_PG_DBNAME", "HL_PG_USER"):
    print("%s=%s" % (key, env[key]))
')"
pw="$($SOPS_DEC "$ORGDIR/secrets.enc" | sed -n 's/^pg_password=//p')"
[[ -n "$pw" ]] || { echo "pg_password missing from $ORGDIR/secrets.enc" >&2; exit 1; }

echo "migrating $ORG"
# shellcheck disable=SC2086 # pg_env is deliberately word-split into -e KEY=VALUE pairs
docker run --rm --network hl-data \
  $(printf ' -e %s' $pg_env) -e HL_PG_PASSWORD="$pw" \
  "$IMAGE_TAG" db-upgrade

printf '%s' "$SPEC" \
  | docker stack deploy --with-registry-auth --detach=false --prune -c - "$ORG"

# Smoke: readiness must include the org's operational Postgres connection. /healthz is
# dependency-free liveness and can stay green while every authenticated route is blocked.
url="https://${ORG}.hl.${DOMAIN}/readyz"
echo "smoke: $url"
for i in $(seq 1 30); do
  if curl -fsS --max-time 5 "$url" >/dev/null 2>&1; then echo "healthy"; exit 0; fi
  sleep 5
done
# The migration already succeeded if we got here, so a failure now is the new image, not
# the schema. update_config.failure_action=rollback means swarm is reverting to the previous
# task on its own; this exit code stops the pipeline and tells the operator to look.
echo "FAILED: $url never returned 200 (swarm rolls back to the previous task)" >&2
exit 1
