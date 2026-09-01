#!/usr/bin/env bash
# Ask ONE org's image about ONE org's database. Read-only; changes nothing.
#
# The single place that knows how to interrogate an org store, because three callers now
# need the same answers and they must not disagree: bin/db-survey.sh (the fleet sweep),
# the fleet bot's upgrade card (which must say "this release needs downtime" BEFORE the
# operator confirms), and an operator asking about one org.
#
# Prints KEY=VALUE lines, always exit 0 unless the org cannot be reached at all:
#
#   image=hidden-layer:main-2d53a52   what the org runs right now
#   era=current|boot-ddl              boot-ddl = an image from before the one-track
#                                     cutover, whose boot still WRITES schema
#   applied=<rev|none>                what alembic_version holds
#   pending=<n>                       revisions this image would apply
#   downtime=<0|1>                    any of them declares requires_downtime
#   head=<rev>                        what this image ships
#   ahead=<table,table>               tables proving the store is AHEAD of the baseline
#
# `era` is decided by BEHAVIOUR, not by comparing git shas: `hl db-heads` exists only from
# the one-track cutover onward, so an image without the command IS a boot-DDL-era image.
# That is the property that matters — those orgs re-create a renamed-away table on their
# next restart (#557), so they must be upgraded before any rename ships.
#
#   db-inspect.sh <org> [image_tag]
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=bin/_pgenv.sh
source "$HERE/bin/_pgenv.sh"
ORG="${1:?usage: db-inspect.sh <org> [image_tag]}"
IMAGE_TAG="${2:-}"

if [[ -z "$IMAGE_TAG" ]]; then
  IMAGE_TAG="$(docker service inspect --format '{{ (index .Spec.TaskTemplate.ContainerSpec.Image) }}' \
               "${ORG}_core" 2>/dev/null | sed 's/@.*//')" || true
  if [[ -z "$IMAGE_TAG" ]]; then
    echo "image="; echo "era=unprovisioned"; exit 0
  fi
fi
echo "image=$IMAGE_TAG"

env_lines="$(hl_pg_env "$ORG" "$IMAGE_TAG" 2>/dev/null)" || {
  echo "era=unreadable"; exit 0; }
pw="$(hl_pg_password "$ORG")"

run() {
  # shellcheck disable=SC2086 # env_lines is deliberately word-split into -e pairs
  docker run --rm --network hl-data \
    $(printf ' -e %s' $env_lines) -e HL_PG_PASSWORD="$pw" "$IMAGE_TAG" "$@" 2>&1
}

heads_out="$(run db-heads || true)"
if ! grep -q '^applied:' <<<"$heads_out"; then
  echo "era=boot-ddl"
  exit 0
fi
echo "era=current"
echo "applied=$(sed -n 's/^applied:  //p' <<<"$heads_out" | tr -d ' ' | sed 's/^(none.*/none/')"

plan_out="$(run db-plan || true)"
if [[ "$plan_out" =~ pending=([0-9]+)\ downtime=([01])\ head=([^[:space:]]+) ]]; then
  echo "pending=${BASH_REMATCH[1]}"
  echo "downtime=${BASH_REMATCH[2]}"
  echo "head=${BASH_REMATCH[3]}"
else
  # An image with db-heads but no db-plan: between the cutover and this change.
  echo "pending=?"; echo "downtime=0"; echo "head=?"
fi

check_out="$(run db-check || true)"
echo "ahead=$(sed -n 's/.*account for: \([^.]*\)\..*/\1/p' <<<"$check_out" | head -1 | tr -d ' ')"
