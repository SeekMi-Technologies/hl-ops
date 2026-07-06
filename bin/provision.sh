#!/usr/bin/env bash
# Onboard ONE org — run once per org, by an operator (or the workflow_dispatch job), NEVER
# from inside an app container. Idempotent + fail-closed: re-running is safe; a missing input
# aborts before any deploy. Fleet-level powers (CREATE DATABASE, mint secret) live only here.
#
# Prereqs (env): PG_ADMIN_URL = postgres://<admin>@<shared-pg-host>:<port>/postgres  (superuser,
#   used only to create the per-org DB + role). SOPS age key available to sops. Run on a swarm
#   manager with the image pullable (docker login ghcr.io done).
#
#   provision.sh <org> <image_tag>
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ORG="${1:?usage: provision.sh <org> <image_tag>}"
IMAGE_TAG="${2:?usage: provision.sh <org> <image_tag>}"
: "${PG_ADMIN_URL:?set PG_ADMIN_URL to the shared-PG superuser URL}"
DB="hl_${ORG}"
ORGDIR="$HERE/orgs/$ORG"

[[ -f "$ORGDIR/config.toml" && -f "$ORGDIR/secrets.enc" ]] \
  || { echo "missing $ORGDIR/{config.toml,secrets.enc} — create them first" >&2; exit 1; }

# 1. Per-org DB + scoped role (password from the org's decrypted secrets). CREATE IF NOT EXISTS
#    semantics via guarded DO blocks so re-runs don't error.
pw="$(sops --decrypt "$ORGDIR/secrets.enc" | sed -n 's/^pg_password=//p')"
[[ -n "$pw" ]] || { echo "pg_password missing from $ORGDIR/secrets.enc" >&2; exit 1; }
echo "ensuring role + database $DB"
psql "$PG_ADMIN_URL" -v ON_ERROR_STOP=1 <<SQL
DO \$\$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '${ORG}') THEN
    CREATE ROLE "${ORG}" LOGIN PASSWORD '${pw}';
  ELSE
    ALTER ROLE "${ORG}" PASSWORD '${pw}';
  END IF;
END \$\$;
SQL
# CREATE DATABASE can't run inside a DO/transaction — guard with a shell check.
if ! psql "$PG_ADMIN_URL" -tAc "SELECT 1 FROM pg_database WHERE datname='${DB}'" | grep -q 1; then
  psql "$PG_ADMIN_URL" -v ON_ERROR_STOP=1 -c "CREATE DATABASE \"${DB}\" OWNER \"${ORG}\";"
fi

# 2. Shared + per-org secrets → docker secrets.
"$HERE/bin/secrets.sh" shared
"$HERE/bin/secrets.sh" org "$ORG"

# 3. Schema init — the IMAGE's own `hl init-db`, scoped to THIS org's DB. The container only
#    ever initializes its own DB; it cannot see or create other orgs.
echo "init schema in $DB"
docker run --rm --network host \
  -e HL_PG_HOST="${PG_HOST:?set PG_HOST (shared pg reachable from the manager)}" \
  -e HL_PG_PORT="${PG_PORT:-5432}" -e HL_PG_DBNAME="$DB" \
  -e HL_PG_USER="$ORG" -e HL_PG_PASSWORD="$pw" \
  "$IMAGE_TAG" init-db

# 4. First deploy (renders + rolling-deploys + smokes).
"$HERE/bin/deploy.sh" "$ORG" "$IMAGE_TAG"

# 5. Bootstrap the first operator (one-shot; creds from the org secrets).
admin_email="$(sops --decrypt "$ORGDIR/secrets.enc" | sed -n 's/^admin_email=//p')"
admin_pw="$(sops --decrypt "$ORGDIR/secrets.enc" | sed -n 's/^admin_password=//p')"
if [[ -n "$admin_email" && -n "$admin_pw" ]]; then
  echo "bootstrapping admin $admin_email"
  docker run --rm --network host \
    -e HL_PG_HOST="$PG_HOST" -e HL_PG_PORT="${PG_PORT:-5432}" -e HL_PG_DBNAME="$DB" \
    -e HL_PG_USER="$ORG" -e HL_PG_PASSWORD="$pw" \
    -e HL_ADMIN_EMAIL="$admin_email" -e HL_ADMIN_PASSWORD="$admin_pw" \
    "$IMAGE_TAG" add-admin || echo "(add-admin skipped/exists)"
fi

echo "provisioned $ORG → https://${ORG}.hl.$(python3 - "$HERE/base.toml" <<'PY'
import sys, tomllib; print(tomllib.load(open(sys.argv[1],'rb')).get("fleet",{}).get("domain","<DOMAIN>"))
PY
)"
