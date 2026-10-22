#!/usr/bin/env bash
# Reload ONE org's database from a dump taken by db-backup.sh. Operator-driven, ALWAYS.
#
# Nothing calls this automatically and nothing should. A restore is not a rollback: it
# discards every write made since the dump was taken, so the machine cannot know whether
# it is the right answer. deploy.sh prints the exact invocation when a deploy fails after
# its migration committed; a human decides between restoring, rolling forward, and
# repairing by hand.
#
# Prereqs (env, same as provision.sh): PG_ADMIN_URL = the shared-PG superuser URL. The
# org role cannot DROP its own database, and re-creating the `vector` extension needs a
# superuser, so this is the one path here with fleet powers.
#
#   db-restore.sh <org> <dumpfile> [--yes]
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# One mutex for all fleet-mutating ops (fleet bot / CD / CI) — see bin/_flock.sh.
# shellcheck source=bin/_flock.sh
source "$HERE/bin/_flock.sh"
# shellcheck source=bin/_pgenv.sh
source "$HERE/bin/_pgenv.sh"
ORG="${1:?usage: db-restore.sh <org> <dumpfile> [--yes]}"
DUMP="${2:?usage: db-restore.sh <org> <dumpfile> [--yes]}"
ASSUME_YES="${3:-}"
: "${PG_ADMIN_URL:?set PG_ADMIN_URL to the shared-PG superuser URL}"
[[ -f "$DUMP" ]] || { echo "no such dump: $DUMP" >&2; exit 1; }

DB="hl_${ORG}"
while IFS= read -r line; do export "${line?}"; done < <(hl_pg_env "$ORG")
PW="$(hl_pg_password "$ORG")"
CLIENT_IMAGE="$(hl_pg_client_image)"

# TYPED, not tapped. Same ceremony as `delete <org> confirm` in the fleet bot, for the
# same reason: an irreversible act should cost a deliberate keystroke, and the operator
# should have to name the thing they are about to overwrite.
if [[ "$ASSUME_YES" != "--yes" ]]; then
  echo "About to REPLACE the live database $DB from:"
  echo "    $DUMP  ($(date -u -r "$DUMP" +%Y-%m-%dT%H:%M:%SZ), $(du -h "$DUMP" | cut -f1))"
  echo
  echo "  - every write to $ORG since that timestamp is DISCARDED"
  echo "  - $ORG is DOWN for the length of the restore"
  echo
  read -r -p "Type the org slug to confirm: " typed
  [[ "$typed" == "$ORG" ]] || { echo "aborted (typed '$typed')"; exit 1; }
fi

had_service=0
if docker service inspect "${ORG}_core" >/dev/null 2>&1; then
  had_service=1
  echo "quiescing ${ORG}_core"
  docker service scale "${ORG}_core=0" >/dev/null
fi

admin_db_url="${PG_ADMIN_URL%/*}/${DB}"
echo "database $DB: drop + recreate"
# Belt for the braces above: a connection from somewhere else (an operator psql, a
# one-shot that outlived its deploy) would make DROP DATABASE fail, and failing HERE —
# after the service is already down — is the worst place to stop.
psql "$PG_ADMIN_URL" -v ON_ERROR_STOP=1 -c \
  "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '${DB}' AND pid <> pg_backend_pid();" \
  >/dev/null
psql "$PG_ADMIN_URL" -v ON_ERROR_STOP=1 -c "DROP DATABASE IF EXISTS \"${DB}\";"
psql "$PG_ADMIN_URL" -v ON_ERROR_STOP=1 -c "CREATE DATABASE \"${DB}\" OWNER \"${ORG}\";"
# pgvector is not a trusted extension, so the scoped org role cannot install it — the
# same reason provision.sh does this as the admin before `hl init-db` ever runs.
psql "$admin_db_url" -v ON_ERROR_STOP=1 -c "CREATE EXTENSION IF NOT EXISTS vector;"

echo "restoring $ORG from $(basename "$DUMP")"
# Through the SERVER's own image, not the postgres-client in whatever container is
# running this: a custom-format archive written by pg16's pg_dump is unreadable to an
# older pg_restore ("unsupported version in file header"), and the bot image's client
# tracks Debian, not the fleet's server.
# --no-comments: the archive carries `COMMENT ON EXTENSION vector`, which only the
# extension's owner (the superuser who installed it) may set — and the schema itself
# defines no comments, so nothing is lost.
docker run --rm --network hl-data \
  -v "$(cd "$(dirname "$DUMP")" && pwd)":/backups:ro \
  -e PGPASSWORD="$PW" "$CLIENT_IMAGE" \
  pg_restore --no-owner --no-comments --exit-on-error \
    -h "$HL_PG_HOST" -p "$HL_PG_PORT" -U "$HL_PG_USER" -d "$HL_PG_DBNAME" \
    "/backups/$(basename "$DUMP")"

if (( had_service )); then
  echo "deploying $ORG (scaling back up)"
  docker service scale "${ORG}_core=1" >/dev/null
fi
echo "restored $DB from $DUMP"
