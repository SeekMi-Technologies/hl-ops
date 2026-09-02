#!/usr/bin/env bash
# Routine (re)deploy of one org's stack — the hot path CD runs on every image bump or
# config edit. Assumes the org is already provisioned (DB + secrets exist). Idempotent:
# `docker stack deploy` does a rolling update. The org core is normally rendered with
# update_config.order=start-first and failure_action=rollback plus a /readyz healthcheck
# (bin/render.py), so the old task keeps serving until the new one is healthy and swarm
# reverts by itself if it never gets there. "Normally" is load-bearing — see THREE PATHS.
#
# ORDER MATTERS: schema first, then roll. `hl db-upgrade` runs as a one-shot against the
# org DB BEFORE the service is touched, so a migration that fails stops the deploy with the
# running task untouched.
#
# THREE PATHS, chosen by asking the image what the migration would actually do
# (`hl db-plan`), because one path cannot be right for all three cases:
#
#   nothing pending          -> roll, exactly as before. The overwhelmingly common deploy.
#   pending, compatible      -> dump first, then migrate, then roll start-first. The
#                               migration lands while the old code still serves, which is
#                               why expand/migrate/contract remains the rule for anything
#                               that wants to keep this path.
#   pending, needs downtime  -> quiesce to zero replicas, THEN dump, then migrate, then
#                               roll with swarm's auto-rollback disabled.
#
# The third path exists because start-first is actively unsafe for a migration the old
# code cannot survive: the old task keeps serving for the whole 120s health window with
# the schema already changed under it, and /readyz only dials Postgres so nothing goes
# red. Quiescing FIRST also makes the dump a real restore point — under start-first the
# old task keeps writing after the dump, so restoring it would silently drop those writes.
# A revision opts into this by declaring `requires_downtime = True`; see db-plan.
#
# An image that predates `hl db-plan` takes the old unconditional path, so this script
# still deploys yesterday's tags.
#
#   deploy.sh <org> <image_tag>
# e.g. deploy.sh acme ghcr.io/seekmi-technologies/hidden-layer:acme-<sha>
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ORG="${1:?usage: deploy.sh <org> <image_tag>}"
IMAGE_TAG="${2:?usage: deploy.sh <org> <image_tag>}"
ORGDIR="$HERE/orgs/$ORG"
BASELINE_ALLOW_AHEAD="${HL_BASELINE_ALLOW_AHEAD:-0}"
BASELINE_ALLOW_AHEAD_ORG="${HL_BASELINE_ALLOW_AHEAD_ORG:-}"
EXPECTED_AHEAD_TABLES="${HL_EXPECTED_AHEAD_TABLES:-}"

# Accept both direct-shell 1/0 and GitHub workflow true/false, then operate on one
# canonical value. Reject typos instead of silently treating them as a disabled gate.
case "$BASELINE_ALLOW_AHEAD" in
  1|true) BASELINE_ALLOW_AHEAD=1 ;;
  0|false|'') BASELINE_ALLOW_AHEAD=0 ;;
  *)
    echo "REFUSING baseline override: HL_BASELINE_ALLOW_AHEAD must be 0/1 or false/true." >&2
    exit 2
    ;;
esac

# The baseline escape hatch is intentionally awkward. It is accepted only for the exact
# org named a second time and the exact sorted table list observed by db-check. A bare
# boolean would turn a one-store recovery decision into a fleet-wide footgun.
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
# Same pinned dotenv store provision.sh uses: .enc has no sops-recognized extension, so sops
# would default to JSON and choke on the leading `#` comment.
SOPS_DEC="sops --decrypt --input-type dotenv --output-type dotenv"
# HL_PG_* derivation + the pg client image, shared with db-backup/restore/rehearse/survey.
# shellcheck source=bin/_pgenv.sh
source "$HERE/bin/_pgenv.sh"
# The box's system python is too old for tomllib (3.11+); read the one scalar we need with sed
# instead. render.py itself runs under the app image's Python 3.12 (below).
DOMAIN="$(sed -n 's/^[[:space:]]*domain[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' "$HERE/base.toml" | head -1)"
: "${DOMAIN:=<DOMAIN>}"

# Ensure the shared embedder exists before any org stack points HL_EMBEDDING_BASE_URL at it.
# The helper is idempotent: it creates the sidecar once, then image-bumps it with deploys.
"$HERE/bin/embedder.sh" "$IMAGE_TAG"

# Refresh secrets (a config/secret edit may have changed them; no-op if unchanged in effect).
"$HERE/bin/secrets.sh" org "$ORG"

echo "deploying $ORG @ $IMAGE_TAG"
# Tell render.py which secrets actually exist so it never references a skipped (blank/optional)
# one — an external secret that isn't present makes `docker stack deploy` fail "secret not found".
PRESENT_SECRETS="$(docker secret ls --format '{{.Name}}' | paste -sd, -)"
# render.py needs Python 3.11+ (tomllib); the box has 3.6, so run it inside the app image (3.12).
# Mount the hl-ops root read-only at /ops for base.toml + orgs/<org>/config.toml. cd to $HERE so
# the compose's relative `./bin/hl-entry.sh` config path resolves on the HOST at deploy time.
cd "$HERE"
SPEC="$(docker run --rm -e HL_PRESENT_SECRETS="$PRESENT_SECRETS" -v "$HERE":/ops:ro -w /ops \
  --entrypoint python3 "$IMAGE_TAG" bin/render.py "$ORG" "$IMAGE_TAG")"

# Schema BEFORE the roll. The connection details come out of the spec we just rendered
# rather than being re-derived here: render.py owns the HL_PG_* defaults (dbname hl_<org>,
# user <org>, host shared-postgres-pgvector), and a second copy of that logic in bash would
# drift the day an org overrides one.
pg_env="$(hl_pg_env_from_spec "$SPEC")"
pw="$($SOPS_DEC "$ORGDIR/secrets.enc" | sed -n 's/^pg_password=//p')"
[[ -n "$pw" ]] || { echo "pg_password missing from $ORGDIR/secrets.enc" >&2; exit 1; }

# shellcheck disable=SC2086 # pg_env is deliberately word-split into -e KEY=VALUE pairs
hl_oneshot() {
  docker run --rm --network hl-data \
    $(printf ' -e %s' $pg_env) -e HL_PG_PASSWORD="$pw" "$IMAGE_TAG" "$@"
}

hl_baseline_override() {
  # Bare Alembic is deliberate: hl db-upgrade has no persistent setting for this escape
  # hatch. The exception is scoped to this one container invocation and this org's DB.
  # shellcheck disable=SC2086 # pg_env is deliberately word-split into -e KEY=VALUE pairs
  docker run --rm --network hl-data --entrypoint alembic \
    $(printf ' -e %s' $pg_env) -e HL_PG_PASSWORD="$pw" "$IMAGE_TAG" \
    -x baseline_allow_ahead=1 -x "dims=${HL_EMBEDDING_DIMS:-384}" upgrade head
}

ahead_tables() {
  # db-check wording has shipped both with and without a trailing full stop. The exact
  # table catalog is the security boundary; punctuation is not part of that catalog.
  sed -n 's/.*account for: \(.*\)$/\1/p' | head -1 | sed 's/[.]$//' | tr -d ' '
}

echo "planning $ORG"
# `|| true`: db-plan exits non-zero on an image that does not have the command (anything
# before this change) and on a store holding a revision this image does not ship. The
# first must keep deploying the old way; the second must stop. They are told apart by
# whether the output parses, not by the exit code.
legacy=0
plan_out="$(hl_oneshot db-plan 2>&1 || true)"
if [[ "$plan_out" =~ pending=([0-9]+)\ downtime=([01]) ]]; then
  pending="${BASH_REMATCH[1]}"; downtime="${BASH_REMATCH[2]}"
  echo "plan: $plan_out"
elif grep -qi "no such command\|Usage:" <<<"$plan_out"; then
  # Pre-db-plan image. Take the historical path: migrate unconditionally, roll start-first.
  pending=1; downtime=0; legacy=1
  echo "plan: image predates db-plan — using the unconditional path"
else
  echo "FAILED: could not plan the migration for $ORG:" >&2
  echo "$plan_out" >&2
  exit 1
fi

dump=""
quiesced=0
rolled=0
migrated=0
replicas=1
baseline_override=0
# However we leave, an org quiesced below must not be ABANDONED at zero replicas.
#
# The two halves are not symmetric, and which one applies is decided by `migrated`:
#
#   Nothing migrated yet — a preflight that raised, a dump that ran out of disk or could
#   not create its directory. The schema is byte-identical to the one the running image
#   was already serving, so bringing that same image back is not a guess and needs no
#   operator. This used to print a hint and stop; on 2026-09-02 that left sandbox down
#   over a backup DIRECTORY, which is not a reason for an org to be offline.
#
#   Migration succeeded, roll did not — now the hint is genuinely all there is. The
#   previous image cannot read the schema that just landed, which is the same reason the
#   downtime path renders with swarm's auto-rollback disabled. Restoring it would put an
#   old task in front of a new schema; the way out is forward.
#
# The restore is BOUNDED. `docker service scale` waits for convergence, and this runs in an
# EXIT trap on a script CI is already failing — a scale that hangs would turn a failed
# deploy into a hung job. On timeout the operator gets the command, which is where we were
# before this trap did anything at all.
trap 'rc=$?; if (( rc != 0 && quiesced == 1 && rolled == 0 )); then
  if (( migrated == 0 )); then
    echo "restoring $ORG to $replicas replica(s): nothing was migrated, so the image it was" >&2
    echo "  already running still fits the schema" >&2
    timeout 180 docker service scale "${ORG}_core=$replicas" >/dev/null 2>&1 \
      || echo "FAILED to restore $ORG — run: docker service scale ${ORG}_core=$replicas" >&2
  else
    echo "NOTE: $ORG is scaled to 0 and was NOT rolled, and the schema HAS been migrated," >&2
    echo "      so the previous image cannot serve it. Roll FORWARD: fix the image and" >&2
    echo "      redeploy. bin/deploy.sh $ORG <fixed-image>" >&2
  fi
fi' EXIT

if (( pending > 0 )); then
  # PREFLIGHT, before anything is dumped or scaled. A store that is AHEAD of the baseline
  # (built by the retired boot-DDL path) migrates GREEN to the right head over a shape
  # nobody designed — see db.tables_ahead_of_baseline. Stopping here costs a stopped
  # deploy with the service untouched; not stopping costs a silently wrong database.
  #
  # Only when the image HAS the command. An image that predates db-check cannot answer,
  # and treating "cannot answer" as "answered badly" would make this script refuse to
  # deploy every tag built before it — including the rollback an operator reaches for
  # when something has already gone wrong.
  if (( legacy == 0 )); then
    check_rc=0
    check_out="$(hl_oneshot db-check 2>&1)" || check_rc=$?
    printf '%s\n' "$check_out"
    if (( check_rc != 0 )); then
      actual_ahead="$(printf '%s\n' "$check_out" | ahead_tables)"
      if [[ "$BASELINE_ALLOW_AHEAD" != "1" ]]; then
        echo "FAILED: $ORG's schema is ahead of the baseline — see above. Nothing was touched." >&2
        exit 1
      fi
      if [[ -z "$actual_ahead" || "$actual_ahead" != "$EXPECTED_AHEAD_TABLES" ]]; then
        echo "REFUSING baseline override: expected '$EXPECTED_AHEAD_TABLES', observed '${actual_ahead:-unparseable}'. Nothing was touched." >&2
        exit 2
      fi
      baseline_override=1
      echo "baseline override authorized for $ORG: $actual_ahead"
    fi
  else
    echo "preflight skipped: this image predates db-check"
  fi

  if (( downtime == 1 )); then
    # QUIESCE FIRST, THEN DUMP. Both halves matter: the old code cannot serve against the
    # new schema, and a dump taken while it is still writing is not a restore point.
    if docker service inspect "${ORG}_core" >/dev/null 2>&1; then
      # Read the count before zeroing it. Every org runs one core today, so a hardcoded 1
      # would be right by accident — and silently wrong the first time one does not.
      replicas="$(docker service inspect "${ORG}_core" \
        --format '{{.Spec.Mode.Replicated.Replicas}}' 2>/dev/null || echo 1)"
      [[ "$replicas" =~ ^[0-9]+$ ]] && (( replicas > 0 )) || replicas=1
      echo "quiescing $ORG (this release cannot run mixed-version)"
      docker service scale "${ORG}_core=0" >/dev/null
      quiesced=1
    fi
    # Re-render with swarm's auto-rollback OFF. Reverting to the previous image would put
    # an old task in front of a schema it cannot read — worse than a stopped roll.
    SPEC="$(docker run --rm \
      -e HL_PRESENT_SECRETS="$PRESENT_SECRETS" -e HL_DEPLOY_NO_ROLLBACK=1 \
      -v "$HERE":/ops:ro -w /ops --entrypoint python3 "$IMAGE_TAG" \
      bin/render.py "$ORG" "$IMAGE_TAG")"
  fi

  # shellcheck disable=SC2086 # newline-separated KEY=VALUE pairs, deliberately split
  export $pg_env HL_PG_PASSWORD="$pw"
  dump="$("$HERE/bin/db-backup.sh" "$ORG" "$IMAGE_TAG" | tee /dev/stderr \
          | sed -n 's/^backed up [^:]*: \([^ ]*\) .*/\1/p')"

  echo "migrating $ORG"
  migration_rc=0
  if (( baseline_override == 1 )); then
    hl_baseline_override || migration_rc=$?
  else
    hl_oneshot db-upgrade || migration_rc=$?
  fi
  if (( migration_rc != 0 )); then
    # The whole series runs in ONE transaction, so the store is unchanged and the dump is
    # untouched insurance rather than something to restore. Say so, or the next operator
    # reaches for db-restore.sh on a database that never moved.
    echo "FAILED: migration failed; the store is unchanged (the upgrade is one transaction)." >&2
    exit 1
  fi
  # From here the previous image no longer fits the store, which is what flips the trap
  # above from "restore it" to "roll forward".
  migrated=1
  # A successful Alembic process is necessary but not sufficient. The store must now be
  # exactly at the image head and the baseline-ahead condition must be gone before roll.
  if (( legacy == 0 )); then
    hl_oneshot db-heads
    hl_oneshot db-check
  fi
fi

printf '%s' "$SPEC" \
  | docker stack deploy --with-registry-auth --detach=false --prune -c - "$ORG"
rolled=1

# Smoke: readiness must include the org's operational Postgres connection. /healthz is
# dependency-free liveness and can stay green while every authenticated route is blocked.
url="https://${ORG}.hl.${DOMAIN}/readyz"
echo "smoke: $url"
for i in $(seq 1 30); do
  if curl -fsS --max-time 5 "$url" >/dev/null 2>&1; then echo "healthy"; exit 0; fi
  sleep 5
done
# The migration already succeeded if we got here, so a failure now is the new image, not
# the schema. What swarm is doing about it depends on the path: on the ordinary path
# update_config.failure_action=rollback is reverting to the previous task by itself; on the
# downtime path rollback is deliberately DISABLED, because the previous image cannot read
# the schema that just landed — so the roll is paused and waiting for a human.
if (( downtime == 1 )); then
  echo "FAILED: $url never returned 200. Auto-rollback is off for this release —" >&2
  echo "the previous image cannot read the migrated schema. Roll FORWARD (fix and redeploy)," >&2
  if [[ -n "$dump" ]]; then
    echo "or restore the pre-migration dump: bin/db-restore.sh $ORG $dump" >&2
  fi
else
  echo "FAILED: $url never returned 200 (swarm rolls back to the previous task)" >&2
  if [[ -n "$dump" ]]; then
    echo "pre-migration dump, if the schema is implicated: $dump" >&2
  fi
fi
exit 1
