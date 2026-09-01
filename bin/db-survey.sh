#!/usr/bin/env bash
# Read-only sweep: where every org's schema actually stands. Changes nothing, anywhere.
#
# The thing to run BEFORE a schema-carrying release, and the answer to two questions the
# fleet could not previously answer without SSH and a lot of typing:
#
#   1. Which orgs would a migration have to move, and does any of it need downtime?
#   2. Which orgs are AHEAD of the baseline (the #557 shape), or still running an image
#      from before the one-track cutover — whose boot still WRITES schema, so one restart
#      after a rename re-creates the table the rename removed?
#
# Formatting only: every answer comes from bin/db-inspect.sh, which is also what the fleet
# bot calls, so the table and the bot's upgrade card can never disagree about an org.
#
# PASS THE IMAGE YOU ARE ABOUT TO DEPLOY. `db-check` and `db-plan` live in the image, so
# an org still on an older tag cannot answer for itself — and the whole point of the
# survey is to run it BEFORE anything is deployed. With a candidate image the questions
# are asked by that image against each org's live database, in read-only one-shots that
# never touch the running service, so the fleet is surveyable on day one instead of after
# everyone has already taken the upgrade the survey exists to gate.
#
#   db-survey.sh [org|all] [candidate_image]
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=bin/_pgenv.sh
source "$HERE/bin/_pgenv.sh"
TARGET="${1:-all}"
PROBE_IMAGE="${2:-}"

if [[ "$TARGET" == "all" ]]; then
  mapfile -t ORGS < <(ls -1 "$HERE/orgs" | sort)
else
  [[ -d "$HERE/orgs/$TARGET" ]] || { echo "unknown org '$TARGET'" >&2; exit 1; }
  ORGS=("$TARGET")
fi

# A digest-pinned service (mark12 today) has no tag to show, and `${ref##*:}` on it
# prints 64 characters of hex that shove every other column off the line.
short_ref() {
  case "$1" in
    *@sha256:*) printf '@%.12s' "${1##*@sha256:}" ;;
    *)          printf '%s' "${1##*:}" ;;
  esac
}

# RENDER THE WHOLE FLEET IN ONE CONTAINER, then hand each org its own values below.
# db-inspect.sh would otherwise render per org, and that container start (~30s cold on
# the manager) was half of what made this command take half an hour. Only possible with
# a candidate image — without one there is no single image to render with, and each org
# falls back to rendering with whatever it runs.
declare -A ORG_ENV=()
if [[ -n "$PROBE_IMAGE" ]]; then
  current_org=""
  while IFS= read -r line; do
    case "$line" in
      "#org="*)   current_org="${line#\#org=}" ;;
      "#error="*) current_org="" ;;
      HL_PG_*)    [[ -z "$current_org" ]] || ORG_ENV[$current_org]+="$line"$'\n' ;;
    esac
  done < <(hl_pg_env_batch "$PROBE_IMAGE" "${ORGS[@]}" 2>/dev/null)
fi

printf '%-12s %-24s %-14s %-8s %s\n' ORG IMAGE APPLIED PENDING NOTES
attention=()
for org in "${ORGS[@]}"; do
  image="" era="" applied="" pending="" downtime="" ahead="" error=""
  while IFS='=' read -r key value; do
    case "$key" in
      image) image="$value" ;; era) era="$value" ;; applied) applied="$value" ;;
      pending) pending="$value" ;; downtime) downtime="$value" ;; ahead) ahead="$value" ;;
      error) error="$value" ;;
    esac
  # shellcheck disable=SC2046 # the pre-rendered KEY=VALUE lines are deliberately split
  done < <(env $(printf '%s' "${ORG_ENV[$org]:-}") \
             "$HERE/bin/db-inspect.sh" "$org" "" "$PROBE_IMAGE" 2>/dev/null \
           || echo "era=unreadable")

  case "$era" in
    unprovisioned)
      printf '%-12s %-24s %-14s %-8s %s\n' "$org" "-" "-" "-" "not provisioned"
      continue ;;
    unreadable)
      printf '%-12s %-24s %-14s %-8s %s\n' "$org" "$(short_ref "$image")" "?" "?" "could not read"
      # Say WHY. "config or database unreachable" sent an operator looking at Postgres
      # for what was a missing `docker login`.
      attention+=("$org: could not be inspected — ${error:-no reason reported}")
      continue ;;
    boot-ddl)
      printf '%-12s %-24s %-14s %-8s %s\n' "$org" "$(short_ref "$image")" "${applied:-none}" \
        "${pending:-?}" "⚠️ BOOT-DDL IMAGE${ahead:+ · 🛑 AHEAD OF BASELINE}"
      attention+=("$org: pre-cutover image ${image##*:} — its boot still writes schema, so one restart after a rename resurrects the renamed table. Upgrade it first.")
      if [[ -n "$ahead" ]]; then
        attention+=("$org: ahead of baseline — carries $ahead. Stamp it or converge it; do not deploy over it.")
      fi
      continue ;;
  esac

  notes=""
  if [[ "${downtime:-0}" == "1" ]]; then notes="⚠️ DOWNTIME"; fi
  # Not a problem, just an unanswered question: the running image is not on this node, so
  # nothing ran it to find out whether its boot still writes schema.
  if [[ "$era" == "unpulled" ]]; then notes="${notes:+$notes · }era unknown (image not local)"; fi
  if [[ -n "$ahead" ]]; then
    notes="${notes:+$notes · }🛑 AHEAD OF BASELINE"
    attention+=("$org: ahead of baseline — carries $ahead. Stamp it or converge it; do not deploy over it.")
  fi
  printf '%-12s %-24s %-14s %-8s %s\n' \
    "$org" "$(short_ref "$image")" "${applied:-none}" "${pending:-?}" "$notes"
done

if ((${#attention[@]})); then
  echo
  echo "needs a decision before the next schema release:"
  printf '  - %s\n' "${attention[@]}"
fi
