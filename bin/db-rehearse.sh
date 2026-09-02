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
BASELINE_ALLOW_AHEAD="${HL_BASELINE_ALLOW_AHEAD:-0}"
BASELINE_ALLOW_AHEAD_ORG="${HL_BASELINE_ALLOW_AHEAD_ORG:-}"
EXPECTED_AHEAD_TABLES="${HL_EXPECTED_AHEAD_TABLES:-}"

# GitHub boolean inputs arrive as "true"/"false", while direct operator invocations
# historically used 1/0. Canonicalize both spellings before any external command so a
# requested exception cannot silently fall back to the ordinary migration path.
case "$BASELINE_ALLOW_AHEAD" in
  1|true) BASELINE_ALLOW_AHEAD=1 ;;
  0|false|'') BASELINE_ALLOW_AHEAD=0 ;;
  *)
    echo "REFUSING baseline override: HL_BASELINE_ALLOW_AHEAD must be 0/1 or false/true." >&2
    exit 2
    ;;
esac

if [[ "$BASELINE_ALLOW_AHEAD" == "1" ]]; then
  [[ "$BASELINE_ALLOW_AHEAD_ORG" == "$ORG" ]] || {
    echo "REFUSING baseline override: HL_BASELINE_ALLOW_AHEAD_ORG must equal '$ORG'." >&2
    exit 2
  }
  [[ "$EXPECTED_AHEAD_TABLES" =~ ^[a-z0-9_]+(,[a-z0-9_]+)*$ ]] || {
    echo "REFUSING baseline override: set an exact comma-separated HL_EXPECTED_AHEAD_TABLES." >&2
    exit 2
  }
fi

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

# The manager HOST is not attached to the hl-data overlay, so its resolver cannot see
# shared-postgres-pgvector. The fleet bot happens to run inside that network and hid this
# bug; GitHub Actions correctly exposed it when invoking the same script over SSH. Every
# admin query therefore uses the server-matched client image on hl-data, just like dumps,
# restores and org-scoped queries below. No Postgres hostname or port is published merely
# to make an operator command work.
admin() {
  local db="$1"; shift
  docker run --rm --network hl-data "$CLIENT_IMAGE" \
    psql "${PG_ADMIN_URL%/*}/${db}" -v ON_ERROR_STOP=1 "$@"
}
admin_pg() {
  docker run --rm --network hl-data "$CLIENT_IMAGE" \
    psql "$PG_ADMIN_URL" -v ON_ERROR_STOP=1 "$@"
}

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

hl_baseline_override() {
  local db="$1"
  # This is Alembic's deliberately narrow escape hatch: one database, one invocation.
  # db-upgrade intentionally has no global config switch for it. The two confirmation
  # values above bind the exception to the named org and to the exact catalog finding
  # observed on the copy before this command can run.
  docker run --rm --network hl-data --entrypoint alembic \
    -e HL_PG_HOST="$HL_PG_HOST" -e HL_PG_PORT="$HL_PG_PORT" \
    -e HL_PG_DBNAME="$db" -e HL_PG_USER="$HL_PG_USER" -e HL_PG_PASSWORD="$PW" \
    "$IMAGE_TAG" -x baseline_allow_ahead=1 \
    -x "dims=${HL_EMBEDDING_DIMS:-384}" upgrade head
}

ahead_tables() {
  # db-check wording has shipped both with and without a trailing full stop. The exact
  # table catalog is the security boundary; punctuation is not part of that catalog.
  sed -n 's/.*account for: \(.*\)$/\1/p' | head -1 | sed 's/[.]$//' | tr -d ' '
}

# The catalog listing the comparison is made of. Columns, constraints AND indexes:
# #557's crash was a constraint that kept its old table's name, and an index can drift
# just as silently while every column and Alembic head still agrees.
#
# `agent_memory_<tenant>` tables are runtime-created tenant collections, not migration
# products. Their names and indexes legitimately differ between a populated org and a
# virgin database, so compare the migrated default collection but exclude dynamic tenant
# collections. Their table names and row counts are preserved separately below.
shape_sql="
SELECT 'column   ' || table_name || '.' || column_name
  FROM information_schema.columns
 WHERE table_schema = 'public'
   AND (table_name !~ '^agent_memory_.+' OR table_name = 'agent_memory_default')
UNION ALL
SELECT 'constraint ' || rel.relname || ' ' || c.conname
  FROM pg_constraint c JOIN pg_class rel ON rel.oid = c.conrelid
  JOIN pg_namespace n ON n.oid = rel.relnamespace
 WHERE n.nspname = 'public'
   AND (rel.relname !~ '^agent_memory_.+' OR rel.relname = 'agent_memory_default')
UNION ALL
SELECT 'index    ' || tablename || ' ' || indexname || ' ' || indexdef
  FROM pg_indexes
 WHERE schemaname = 'public'
   AND (tablename !~ '^agent_memory_.+' OR tablename = 'agent_memory_default')
ORDER BY 1"
query() {
  local db="$1" sql="$2"
  docker run --rm --network hl-data -e PGPASSWORD="$PW" "$CLIENT_IMAGE" \
    psql -qtAX -h "$HL_PG_HOST" -p "$HL_PG_PORT" -U "$HL_PG_USER" -d "$db" -c "$sql"
}
shape() {
  query "$1" "$shape_sql"
}

count_rows() {
  local db="$1" table="$2"
  if [[ "$(query "$db" "SELECT to_regclass('public.$table') IS NOT NULL")" == "t" ]]; then
    query "$db" "SELECT count(*) FROM $table"
  else
    printf '0\n'
  fi
}

dynamic_memory_counts() {
  local db="$1" table
  while IFS= read -r table; do
    [[ -n "$table" ]] || continue
    printf '%s=%s;' "$table" "$(count_rows "$db" "$table")"
  done < <(query "$db" "
    SELECT tablename FROM pg_tables
     WHERE schemaname = 'public'
       AND tablename ~ '^agent_memory_.+'
       AND tablename <> 'agent_memory_default'
     ORDER BY tablename")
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

# Counts are privacy-safe and catch a green shape migration that silently dropped rows.
# The schedule table is expected to change its NAME, not its cardinality; the other
# tables below are the identity/integration/task and Realtime ledgers this incident must
# preserve. Capture on the frozen copy, never by querying the still-live org repeatedly.
before_person="$(count_rows "$COPY_DB" person)"
before_identities="$(count_rows "$COPY_DB" user_identities)"
before_integrations="$(count_rows "$COPY_DB" integrations)"
before_tasks="$(count_rows "$COPY_DB" tasks)"
before_automations="$(count_rows "$COPY_DB" schedules)"
before_voice_sessions="$(count_rows "$COPY_DB" realtime_voice_sessions)"
before_turn_outbox="$(count_rows "$COPY_DB" realtime_turn_outbox)"
before_hangup_outbox="$(count_rows "$COPY_DB" realtime_hangup_outbox)"
before_tool_calls="$(count_rows "$COPY_DB" realtime_tool_calls)"
before_dynamic_memory="$(dynamic_memory_counts "$COPY_DB")"
echo "copy row counts before: person=$before_person identities=$before_identities integrations=$before_integrations tasks=$before_tasks schedules=$before_automations voice_sessions=$before_voice_sessions turn_outbox=$before_turn_outbox hangup_outbox=$before_hangup_outbox tool_calls=$before_tool_calls dynamic_memory=${before_dynamic_memory:-none}"

echo "--- db-check on the copy"
check_rc=0
check_out="$(hl "$COPY_DB" db-check 2>&1)" || check_rc=$?
printf '%s\n' "$check_out"
baseline_override=0
if (( check_rc != 0 )); then
  actual_ahead="$(printf '%s\n' "$check_out" | ahead_tables)"
  if [[ "$BASELINE_ALLOW_AHEAD" != "1" ]]; then
    echo "rehearsal stopped: the copy is ahead of baseline and no explicit override was supplied." >&2
    exit 1
  elif [[ -z "$actual_ahead" || "$actual_ahead" != "$EXPECTED_AHEAD_TABLES" ]]; then
    echo "REFUSING baseline override: expected '$EXPECTED_AHEAD_TABLES', observed '${actual_ahead:-unparseable}'." >&2
    exit 2
  else
    baseline_override=1
    echo "baseline override authorized for copy of $ORG: $actual_ahead"
  fi
fi

echo "--- db-plan on the copy"
hl "$COPY_DB" db-plan

echo "--- db-upgrade on the copy"
upgrade_rc=0
if (( baseline_override == 1 )); then
  hl_baseline_override "$COPY_DB" || upgrade_rc=$?
else
  hl "$COPY_DB" db-upgrade || upgrade_rc=$?
fi
if (( upgrade_rc == 0 )); then
  echo "--- db-check after upgrade"
  check_rc=0
  hl "$COPY_DB" db-check || check_rc=$?
fi

if (( upgrade_rc == 0 )); then
  after_person="$(count_rows "$COPY_DB" person)"
  after_identities="$(count_rows "$COPY_DB" user_identities)"
  after_integrations="$(count_rows "$COPY_DB" integrations)"
  after_tasks="$(count_rows "$COPY_DB" tasks)"
  after_automations="$(count_rows "$COPY_DB" automations)"
  after_voice_sessions="$(count_rows "$COPY_DB" realtime_voice_sessions)"
  after_turn_outbox="$(count_rows "$COPY_DB" realtime_turn_outbox)"
  after_hangup_outbox="$(count_rows "$COPY_DB" realtime_hangup_outbox)"
  after_tool_calls="$(count_rows "$COPY_DB" realtime_tool_calls)"
  after_dynamic_memory="$(dynamic_memory_counts "$COPY_DB")"
  echo "copy row counts after:  person=$after_person identities=$after_identities integrations=$after_integrations tasks=$after_tasks automations=$after_automations voice_sessions=$after_voice_sessions turn_outbox=$after_turn_outbox hangup_outbox=$after_hangup_outbox tool_calls=$after_tool_calls dynamic_memory=${after_dynamic_memory:-none}"
  [[ "$before_person" == "$after_person" \
     && "$before_identities" == "$after_identities" \
     && "$before_integrations" == "$after_integrations" \
     && "$before_tasks" == "$after_tasks" \
     && "$before_automations" == "$after_automations" \
     && "$before_voice_sessions" == "$after_voice_sessions" \
     && "$before_turn_outbox" == "$after_turn_outbox" \
     && "$before_hangup_outbox" == "$after_hangup_outbox" \
     && "$before_tool_calls" == "$after_tool_calls" \
     && "$before_dynamic_memory" == "$after_dynamic_memory" ]] || {
    echo "rehearsal FAILED: a protected table changed row count." >&2
    exit 1
  }
fi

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
