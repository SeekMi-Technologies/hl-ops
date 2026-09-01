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
#   db-survey.sh [org|all]
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET="${1:-all}"

if [[ "$TARGET" == "all" ]]; then
  mapfile -t ORGS < <(ls -1 "$HERE/orgs" | sort)
else
  [[ -d "$HERE/orgs/$TARGET" ]] || { echo "unknown org '$TARGET'" >&2; exit 1; }
  ORGS=("$TARGET")
fi

printf '%-12s %-24s %-14s %-8s %s\n' ORG IMAGE APPLIED PENDING NOTES
attention=()
for org in "${ORGS[@]}"; do
  image="" era="" applied="" pending="" downtime="" ahead=""
  while IFS='=' read -r key value; do
    case "$key" in
      image) image="$value" ;; era) era="$value" ;; applied) applied="$value" ;;
      pending) pending="$value" ;; downtime) downtime="$value" ;; ahead) ahead="$value" ;;
    esac
  done < <("$HERE/bin/db-inspect.sh" "$org" 2>/dev/null || echo "era=unreadable")

  case "$era" in
    unprovisioned)
      printf '%-12s %-24s %-14s %-8s %s\n' "$org" "-" "-" "-" "not provisioned"
      continue ;;
    unreadable)
      printf '%-12s %-24s %-14s %-8s %s\n' "$org" "${image##*:}" "?" "?" "could not read"
      attention+=("$org: could not be inspected — config or database unreachable")
      continue ;;
    boot-ddl)
      printf '%-12s %-24s %-14s %-8s %s\n' "$org" "${image##*:}" "?" "?" "⚠️ BOOT-DDL IMAGE"
      attention+=("$org: pre-cutover image ${image##*:} — its boot still writes schema, so one restart after a rename resurrects the renamed table. Upgrade it first.")
      continue ;;
  esac

  notes=""
  [[ "${downtime:-0}" == "1" ]] && notes="⚠️ DOWNTIME"
  if [[ -n "$ahead" ]]; then
    notes="${notes:+$notes · }🛑 AHEAD OF BASELINE"
    attention+=("$org: ahead of baseline — carries $ahead. Stamp it or converge it; do not deploy over it.")
  fi
  printf '%-12s %-24s %-14s %-8s %s\n' \
    "$org" "${image##*:}" "${applied:-none}" "${pending:-?}" "$notes"
done

if ((${#attention[@]})); then
  echo
  echo "needs a decision before the next schema release:"
  printf '  - %s\n' "${attention[@]}"
fi
