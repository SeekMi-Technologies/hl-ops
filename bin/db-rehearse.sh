#!/usr/bin/env bash
# Run the migration on a COPY of one org's database, and diff the result against what a
# clean database would have produced. Read-only with respect to the live store.
#
# WHY THIS EXISTS. A migration that fails is safe: the series runs in one transaction, so
# the store is unchanged and the deploy stops. A migration that SUCCEEDS on a store whose
# history is not what we think it is, is not — that is #557, where a database built by
# the retired boot-DDL path migrated green to the correct head while carrying a
# resurrected table, an extra table, and five orphan columns. Every head matched. No
# column was missing. Nothing in the fleet could see it. The only thing that CAN see it
# is this comparison, so it happens here, on a copy, before the live store is touched.
#
# Prereqs (env): PG_ADMIN_URL (creates and drops the two scratch databases).
#
#   db-rehearse.sh <org> [image_tag]
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=bin/_pgenv.sh
source "$HERE/bin/_pgenv.sh"
ORG="${1:?usage: db-rehearse.sh <org> [image_tag]}"
IMAGE_TAG="${2:-}"
: "${PG_ADMIN_URL:?set PG_ADMIN_URL to the shared-PG superuser URL}"

if [[ -z "$IMAGE_TAG" ]]; then
  IMAGE_TAG="$(docker service inspect --format '{{ (index .Spec.TaskTemplate.ContainerSpec.Image) }}' \
               "${ORG}_core" 2>/dev/null | sed 's/@.*//')"
  [[ -n "$IMAGE_TAG" ]] || { echo "no ${ORG}_core service — pass an image tag" >&2; exit 1; }
fi

while IFS= read -r line; do export "${line?}"; done < <(hl_pg_env "$ORG" "$IMAGE_TAG")
PW="$(hl_pg_password "$ORG")"
CLIENT_IMAGE="$(hl_pg_client_image)"
COPY_DB="${HL_PG_DBNAME}_rehearsal"
VIRGIN_DB="${HL_PG_DBNAME}_virgin"

admin() { psql "${PG_ADMIN_URL%/*}/${1}" -v ON_ERROR_STOP=1 "${@:2}"; }
admin_pg() { psql "$PG_ADMIN_URL" -v ON_ERROR_STOP=1 "$@"; }

# A leftover from a run that died mid-way is a REPORT, not something to silently reuse:
# its contents are unknown, and a rehearsal against unknown input proves nothing.
for db in "$COPY_DB" "$VIRGIN_DB"; do
  if admin_pg -tAc "SELECT 1 FROM pg_database WHERE datname='${db}'" | grep -q 1; then
    echo "REFUSING: $db already exists — a previous rehearsal did not clean up." >&2
    echo "Inspect it, then: psql \"\$PG_ADMIN_URL\" -c 'DROP DATABASE \"$db\"'" >&2
    exit 1
  fi
done

cleanup() {
  for db in "$COPY_DB" "$VIRGIN_DB"; do
    admin_pg -c "DROP DATABASE IF EXISTS \"${db}\";" >/dev/null 2>&1 || true
  done
}
trap cleanup EXIT

hl() {  # run one of the image's db commands against an arbitrary database
  local db="$1"; shift
  docker run --rm --network hl-data \
    -e HL_PG_HOST="$HL_PG_HOST" -e HL_PG_PORT="$HL_PG_PORT" \
    -e HL_PG_DBNAME="$db" -e HL_PG_USER="$HL_PG_USER" -e HL_PG_PASSWORD="$PW" \
    "$IMAGE_TAG" "$@"
}

# The catalog listing the comparison is made of. Columns AND constraint names: #557's
# crash was a constraint that kept its old table's name, and a column-only diff would
# have called that store identical to a clean one.
shape_sql="
SELECT 'column   ' || table_name || '.' || column_name
  FROM information_schema.columns WHERE table_schema = 'public'
UNION ALL
SELECT 'constraint ' || rel.relname || ' ' || c.conname
  FROM pg_constraint c JOIN pg_class rel ON rel.oid = c.conrelid
  JOIN pg_namespace n ON n.oid = rel.relnamespace WHERE n.nspname = 'public'
ORDER BY 1"
shape() {
  docker run --rm --network hl-data -e PGPASSWORD="$PW" "$CLIENT_IMAGE" \
    psql -qtAX -h "$HL_PG_HOST" -p "$HL_PG_PORT" -U "$HL_PG_USER" -d "$1" -c "$shape_sql"
}

echo "rehearsing $ORG @ ${IMAGE_TAG##*:}"

echo "backing up $ORG (rehearsal source)"
dump="$(BACKUP_DIR="${BACKUP_DIR:-/opt/hl-fleet/backups}" "$HERE/bin/db-backup.sh" "$ORG" "$IMAGE_TAG" \
        | tee /dev/stderr | sed -n 's/^backed up .*: \([^ ]*\) .*/\1/p')"
[[ -f "$dump" ]] || { echo "backup produced no usable dump" >&2; exit 1; }

echo "cloning into $COPY_DB"
admin_pg -c "CREATE DATABASE \"${COPY_DB}\" OWNER \"${HL_PG_USER}\";"
admin "$COPY_DB" -c "CREATE EXTENSION IF NOT EXISTS vector;"
docker run --rm --network hl-data -v "$(cd "$(dirname "$dump")" && pwd)":/backups:ro \
  -e PGPASSWORD="$PW" "$CLIENT_IMAGE" \
  pg_restore --no-owner --no-comments --exit-on-error \
    -h "$HL_PG_HOST" -p "$HL_PG_PORT" -U "$HL_PG_USER" -d "$COPY_DB" \
    "/backups/$(basename "$dump")"

echo "--- db-check on the copy"
check_rc=0
hl "$COPY_DB" db-check || check_rc=$?

echo "--- db-plan on the copy"
hl "$COPY_DB" db-plan

echo "--- db-upgrade on the copy"
upgrade_rc=0
hl "$COPY_DB" db-upgrade || upgrade_rc=$?

echo "building a virgin comparison database"
admin_pg -c "CREATE DATABASE \"${VIRGIN_DB}\" OWNER \"${HL_PG_USER}\";"
admin "$VIRGIN_DB" -c "CREATE EXTENSION IF NOT EXISTS vector;"
hl "$VIRGIN_DB" db-upgrade >/dev/null

echo "--- heads"
echo "copy:   $(hl "$COPY_DB" db-heads 2>&1 | sed -n 's/^applied:  //p')"
echo "virgin: $(hl "$VIRGIN_DB" db-heads 2>&1 | sed -n 's/^applied:  //p')"

echo "--- shape diff (copy vs virgin)"
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"; cleanup' EXIT
shape "$COPY_DB"   > "$tmp/copy.txt"
shape "$VIRGIN_DB" > "$tmp/virgin.txt"
if diff -u "$tmp/virgin.txt" "$tmp/copy.txt" > "$tmp/diff.txt"; then
  echo "IDENTICAL — this org migrates to the same shape as a clean database."
else
  echo "DIFFERENT — this org would NOT land on the clean shape:"
  sed -n '3,200p' "$tmp/diff.txt"
  echo
  echo "  '-' = a clean database has it and this org would not"
  echo "  '+' = this org would carry something a clean database never has"
  exit 1
fi

(( check_rc == 0 && upgrade_rc == 0 )) || {
  echo "rehearsal FAILED (db-check=$check_rc db-upgrade=$upgrade_rc)" >&2; exit 1; }
echo "rehearsal clean for $ORG"
