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
# TWO IMAGES, because there are two questions. `era` and `applied` are facts about what
# the org is RUNNING, so they are asked of the running image. `pending`, `downtime` and
# `ahead` are questions about a CANDIDATE — "what would deploying this do to this store"
# — so an optional second image answers those.
#
# That split is what makes the fleet surveyable before anything is deployed. The commands
# live in the image, so an org still on an older tag cannot answer for itself; pointing a
# NEW image at its database answers anyway, because these are read-only one-shots that
# take the connection from env and never touch the running service. Without it the check
# would be unusable until every org had already been upgraded once — which is exactly the
# deploy we want it to gate.
#
#   db-inspect.sh <org> [running_image] [probe_image]
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=bin/_pgenv.sh
source "$HERE/bin/_pgenv.sh"
ORG="${1:?usage: db-inspect.sh <org> [running_image] [probe_image]}"
IMAGE_TAG="${2:-}"
PROBE_IMAGE="${3:-}"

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

run() {  # the RUNNING image: what is this org actually on
  # shellcheck disable=SC2086 # env_lines is deliberately word-split into -e pairs
  docker run --rm --network hl-data \
    $(printf ' -e %s' $env_lines) -e HL_PG_PASSWORD="$pw" "$IMAGE_TAG" "$@" 2>&1
}

probe() {  # the CANDIDATE image: what would deploying it do to this store
  # shellcheck disable=SC2086 # env_lines is deliberately word-split into -e pairs
  docker run --rm --network hl-data \
    $(printf ' -e %s' $env_lines) -e HL_PG_PASSWORD="$pw" \
    "${PROBE_IMAGE:-$IMAGE_TAG}" "$@" 2>&1
}

heads_out="$(run db-heads || true)"
if ! grep -q '^applied:' <<<"$heads_out"; then
  echo "era=boot-ddl"
  # A boot-DDL org can still be probed with a newer image — and it is the one most worth
  # probing, since its boot is what writes the schema this asks about. Only bail early
  # when there is no candidate to ask.
  [[ -n "$PROBE_IMAGE" ]] || exit 0
else
  echo "era=current"
fi
applied_out="$(probe db-heads || true)"
grep -q '^applied:' <<<"$applied_out" || applied_out="$heads_out"
echo "applied=$(sed -n 's/^applied:  //p' <<<"$applied_out" | tr -d ' ' | sed 's/^(none.*/none/')"

plan_out="$(probe db-plan || true)"
if [[ "$plan_out" =~ pending=([0-9]+)\ downtime=([01])\ head=([^[:space:]]+) ]]; then
  echo "pending=${BASH_REMATCH[1]}"
  echo "downtime=${BASH_REMATCH[2]}"
  echo "head=${BASH_REMATCH[3]}"
else
  # An image with db-heads but no db-plan: between the cutover and this change.
  echo "pending=?"; echo "downtime=0"; echo "head=?"
fi

check_out="$(probe db-check || true)"
echo "ahead=$(sed -n 's/.*account for: \([^.]*\)\..*/\1/p' <<<"$check_out" | head -1 | tr -d ' ')"
