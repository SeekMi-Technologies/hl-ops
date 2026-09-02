#!/usr/bin/env bash
# Dump ONE org's database, before something irreversible happens to it.
#
# Called by deploy.sh whenever a deploy has migrations to run, and by an operator (or
# the fleet bot's `backup <org>`) on demand. Needs NO admin credentials: the org role
# owns hl_<org> (provision.sh creates the database OWNER <org>), so it can dump it.
#
# WHAT THIS IS AND IS NOT. A failed migration does not need this file: migrations/env.py
# runs the whole series in ONE transaction and Postgres DDL is transactional, so a
# migration that raises leaves the database byte-identical and deploy.sh stops before the
# service is touched. This dump is for the cases that transaction cannot undo — a
# migration that SUCCEEDS and cannot be reversed (a rename whose downgrade() raises), and
# a new image that turns out not to be able to serve the schema it just migrated to.
# Restoring is therefore a human decision (bin/db-restore.sh), never automatic: it
# discards every write made since the dump.
#
#   db-backup.sh <org> [image_tag]
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=bin/_pgenv.sh
source "$HERE/bin/_pgenv.sh"
ORG="${1:?usage: db-backup.sh <org> [image_tag]}"
IMAGE_TAG="${2:-}"

# Under /opt/hl-fleet on purpose: that path is a host bind mounted at the SAME path
# inside and outside the fleet-bot container (bot/stack.yml), which is what lets the bot
# list and prune these files while `docker run -v` below still resolves them on the host.
BACKUP_DIR="${BACKUP_DIR:-/opt/hl-fleet/backups}"
KEEP="${BACKUP_KEEP:-5}"

# deploy.sh has already rendered the spec and exported these; a standalone run has not.
if [[ -z "${HL_PG_DBNAME:-}" ]]; then
  while IFS= read -r line; do export "${line?}"; done < <(hl_pg_env "$ORG" "$IMAGE_TAG")
fi
PGPASSWORD_VALUE="${HL_PG_PASSWORD:-$(hl_pg_password "$ORG")}"
CLIENT_IMAGE="$(hl_pg_client_image)"

dest_dir="$BACKUP_DIR/$ORG"
# CREATE IT THROUGH THE DAEMON, for the same reason the dump below is WRITTEN through a
# bind mount rather than a redirect: this script runs both as root (inside the fleet-bot
# container) and as the unprivileged CD user over SSH, while /opt/hl-fleet is root-owned.
# A host `mkdir -p` therefore succeeds for the bot and fails EACCES for CD — and because
# deploy.sh calls this AFTER quiescing, a directory that could not be created is not a
# missed backup, it is an org that stays down. That is exactly what happened to sandbox on
# 2026-09-02, on a path the bot route had been exercising green for weeks.
#
# The daemon runs as root and creates a missing `-v` source itself. The chown hands the
# result back to whoever invoked us, because everything after this — df, the retention
# `rm`, the `.latest` pointer — runs on the HOST as that caller.
if [[ ! -d "$dest_dir" ]]; then
  docker run --rm --entrypoint sh -v "$BACKUP_DIR":/backups "$CLIENT_IMAGE" \
    -c 'mkdir -p "/backups/$1" && chown "$2:$3" "/backups/$1"' \
    _ "$ORG" "$(id -u)" "$(id -g)"
fi

psql_q() {
  docker run --rm --network hl-data -e PGPASSWORD="$PGPASSWORD_VALUE" "$CLIENT_IMAGE" \
    psql -qtAX -h "$HL_PG_HOST" -p "$HL_PG_PORT" -U "$HL_PG_USER" -d "$HL_PG_DBNAME" -c "$1"
}

# Name the file after the revision it can restore TO. A dump whose head you have to guess
# is a dump nobody dares use.
head_at="$(psql_q "SELECT string_agg(version_num, '+') FROM alembic_version" 2>/dev/null || true)"
head_at="${head_at:-none}"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
dest="$dest_dir/${stamp}-${head_at}.dump"

# FREE SPACE FIRST, because the failure mode of running out mid-dump is a truncated file
# that LOOKS like a backup. pg_dump -Fc compresses, so the raw database size is a
# deliberate over-estimate — this refuses to start rather than half-finish.
db_bytes="$(psql_q "SELECT pg_database_size(current_database())")"
avail_bytes=$(( $(df --output=avail -k "$dest_dir" | tail -1) * 1024 ))
if (( avail_bytes < db_bytes )); then
  echo "REFUSING: $HL_PG_DBNAME is $((db_bytes/1024/1024))MiB but only \
$((avail_bytes/1024/1024))MiB free on $dest_dir. Free space or set BACKUP_DIR." >&2
  exit 1
fi

echo "backing up $ORG -> $dest"
# WRITE THROUGH THE BIND MOUNT, not a stdout redirect. `-v` is resolved by the HOST
# daemon, so the file lands on the manager whether this script was launched from an
# operator's shell or from inside the fleet-bot container. `> $dest` would write into
# whichever filesystem the CALLER happens to have — the same host-vs-container trap the
# `-v "$HERE":/ops` comment in deploy.sh documents.
docker run --rm --network hl-data \
  -v "$dest_dir":/backups \
  -e PGPASSWORD="$PGPASSWORD_VALUE" "$CLIENT_IMAGE" \
  pg_dump -Fc --no-owner \
    -h "$HL_PG_HOST" -p "$HL_PG_PORT" -U "$HL_PG_USER" -d "$HL_PG_DBNAME" \
    -f "/backups/$(basename "$dest")"

size="$(du -h "$dest" | cut -f1)"
echo "backed up $ORG: $dest ($size, head $head_at)"

# Retention runs AFTER a successful dump and never empties the directory: pruning to make
# room for a dump that then fails would trade a real backup for no backup.
mapfile -t old < <(ls -1t "$dest_dir"/*.dump 2>/dev/null | tail -n "+$((KEEP + 1))")
for f in "${old[@]:-}"; do
  [[ -n "$f" ]] || continue
  echo "pruning $f"
  rm -f "$f"
done

# For deploy.sh's failure message and the bot's restore hint.
printf '%s\n' "$dest" > "$dest_dir/.latest"
