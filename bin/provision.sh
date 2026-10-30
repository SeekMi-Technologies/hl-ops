#!/usr/bin/env bash
# Onboard ONE org — run once per org, by an operator (or the workflow_dispatch job), NEVER
# from inside an app container. Idempotent + fail-closed: re-running is safe; a missing input
# aborts before any deploy. Fleet-level powers (CREATE DATABASE, mint secret) live only here.
#
# Prereqs (env): PG_ADMIN_URL = postgres://<admin>@<shared-pg-host>:<port>/postgres  (superuser,
#   used only to create the per-org DB + role). PG_HOST = the shared PG's DNS name on the
#   hl-data overlay (shared-postgres-pgvector) — the init-db/add-admin one-shots attach to
#   hl-data, so a host address like 127.0.0.1 will NOT work. SOPS age key available to sops.
#   Run on a swarm manager with the image pullable (docker login ghcr.io done).
#
#   provision.sh <org> <image_tag>
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# One mutex for all fleet-mutating ops (fleet bot / CD / CI) — see bin/_flock.sh.
# shellcheck source=bin/_flock.sh
source "$HERE/bin/_flock.sh"
ORG="${1:?usage: provision.sh <org> <image_tag>}"
IMAGE_TAG="${2:?usage: provision.sh <org> <image_tag>}"
: "${PG_ADMIN_URL:?set PG_ADMIN_URL to the shared-PG superuser URL}"
DB="hl_${ORG}"
ORGDIR="$HERE/orgs/$ORG"
# .enc has no sops-recognized extension → sops defaults to JSON and chokes on the leading `#`
# comment ("invalid character '#'"). Pin the dotenv store for every decrypt.
SOPS_DEC="sops --decrypt --input-type dotenv --output-type dotenv"

[[ -f "$ORGDIR/config.toml" && -f "$ORGDIR/secrets.enc" ]] \
  || { echo "missing $ORGDIR/{config.toml,secrets.enc} — create them first" >&2; exit 1; }

# 1. Per-org DB + scoped role (password from the org's decrypted secrets). CREATE IF NOT EXISTS
#    semantics via guarded DO blocks so re-runs don't error.
pw="$($SOPS_DEC "$ORGDIR/secrets.enc" | sed -n 's/^pg_password=//p')"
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

# pgvector's `vector` extension needs a SUPERUSER to install and isn't a "trusted" extension, so
# the scoped org role can't create it. Install it once in the org DB as the admin; `hl init-db`
# (run as the org role) then hits CREATE EXTENSION IF NOT EXISTS as a privilege-free no-op.
ADMIN_ORG_URL="${PG_ADMIN_URL%/*}/${DB}"          # swap the admin URL's dbname to hl_<org>
echo "ensuring pgvector extension in $DB"
psql "$ADMIN_ORG_URL" -v ON_ERROR_STOP=1 -c "CREATE EXTENSION IF NOT EXISTS vector;"

# 2. Shared + per-org secrets → docker secrets.
"$HERE/bin/secrets.sh" shared
"$HERE/bin/secrets.sh" org "$ORG"

# 2b. The org's artifact blob store: bucket hl-<org> + its own Contabo user + isolation
#     policy, and the user's S3 keys as <org>_blob_* docker secrets (bin/blobstore.py via
#     bin/_blob.sh — the same ensure deploy.sh runs). Fail-closed: no bucket, no org.
# shellcheck source=bin/_blob.sh
source "$HERE/bin/_blob.sh"
hl_blob_ensure "$ORG"

# 2c. Disk: prune stale app images, refuse to pull onto a near-full disk (bin/_disk.sh).
# shellcheck source=bin/_disk.sh
source "$HERE/bin/_disk.sh"
hl_disk_preflight "$IMAGE_TAG"

# 3. Schema init — the IMAGE's own `hl init-db`, scoped to THIS org's DB. The container only
#    ever initializes its own DB; it cannot see or create other orgs.
echo "init schema in $DB"
docker run --rm --network hl-data \
  -e HL_PG_HOST="${PG_HOST:?set PG_HOST (shared PG DNS name on the hl-data network)}" \
  -e HL_PG_PORT="${PG_PORT:-5432}" -e HL_PG_DBNAME="$DB" \
  -e HL_PG_USER="$ORG" -e HL_PG_PASSWORD="$pw" \
  "$IMAGE_TAG" init-db

# 4. First deploy (renders + rolling-deploys + smokes).
"$HERE/bin/deploy.sh" "$ORG" "$IMAGE_TAG"

# 5. Bootstrap the first operator (one-shot; creds from the org secrets).
admin_email="$($SOPS_DEC "$ORGDIR/secrets.enc" | sed -n 's/^admin_email=//p')"
admin_pw="$($SOPS_DEC "$ORGDIR/secrets.enc" | sed -n 's/^admin_password=//p')"
if [[ -n "$admin_email" && -n "$admin_pw" ]]; then
  echo "bootstrapping admin $admin_email"
  docker run --rm --network hl-data \
    -e HL_PG_HOST="$PG_HOST" -e HL_PG_PORT="${PG_PORT:-5432}" -e HL_PG_DBNAME="$DB" \
    -e HL_PG_USER="$ORG" -e HL_PG_PASSWORD="$pw" \
    -e HL_ADMIN_EMAIL="$admin_email" -e HL_ADMIN_PASSWORD="$admin_pw" \
    "$IMAGE_TAG" add-admin || echo "(add-admin skipped/exists)"
fi

# The org's own [deploy].domain wins over the fleet's, as in render.py.
_read_domain() { sed -n 's/^[[:space:]]*domain[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' "$1" 2>/dev/null | head -1; }
DOMAIN="$(_read_domain "$HERE/orgs/$ORG/config.toml")"
: "${DOMAIN:=$(_read_domain "$HERE/base.toml")}"
echo "provisioned $ORG → https://${ORG}.${DOMAIN:-<DOMAIN>}"
