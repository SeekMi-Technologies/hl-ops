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
# One mutex for all fleet-mutating ops (fleet bot / CD / CI) — see bin/_flock.sh.
# shellcheck source=bin/_flock.sh
source "$HERE/bin/_flock.sh"
ORG="${1:?usage: deploy.sh <org> <image_tag>}"
IMAGE_TAG="${2:?usage: deploy.sh <org> <image_tag>}"
ORGDIR="$HERE/orgs/$ORG"
# Same pinned dotenv store provision.sh uses: .enc has no sops-recognized extension, so sops
# would default to JSON and choke on the leading `#` comment.
SOPS_DEC="sops --decrypt --input-type dotenv --output-type dotenv"
# HL_PG_* derivation + the pg client image, shared with db-backup/restore/rehearse/survey.
# shellcheck source=bin/_pgenv.sh
source "$HERE/bin/_pgenv.sh"
# shellcheck source=bin/_blob.sh
source "$HERE/bin/_blob.sh"
# The box's system python is too old for tomllib (3.11+); read the one scalar we need with sed
# instead. render.py itself runs under the app image's Python 3.12 (below).
# The org's own [deploy].domain wins over the fleet's, as in render.py.
_read_domain() { sed -n 's/^[[:space:]]*domain[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' "$1" 2>/dev/null | head -1; }
DOMAIN="$(_read_domain "$HERE/orgs/$ORG/config.toml")"
: "${DOMAIN:=$(_read_domain "$HERE/base.toml")}"
: "${DOMAIN:=<DOMAIN>}"

# Ensure the shared embedder exists before any org stack points HL_EMBEDDING_BASE_URL at it.
#
# NOT "$IMAGE_TAG". This line used to hand the helper the tag of whichever org was deploying, and
# since every org carries its own tag that re-imaged the FLEET-WIDE sidecar on every deploy — a
# stop-first roll of a process that loads its model at import and so serves nothing until it is
# back, several times a day, plus a shared service whose version was "whatever org deployed
# last" (a sandbox deploy off a feature branch put that branch in front of all 13 orgs). The
# embedder is a fleet decision and gets a fleet-pinned tag; bumping it is an explicit act
# (edit base.toml, run bin/embedder.sh). With the helper now idempotent this call is a no-op on
# the routine deploy, which is the point: an org deploy must not touch shared infrastructure.
EMBEDDER_IMAGE="$(sed -n 's/^[[:space:]]*embedder_image[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' "$HERE/base.toml" | head -1)"
if [ -z "$EMBEDDER_IMAGE" ]; then
  echo "base.toml [fleet].embedder_image is unset; refusing to fall back to this org's tag" >&2
  exit 1
fi
# Before anything pulls: drop the app images earlier deploys left on this node and refuse
# to go on if the disk is still short (bin/_disk.sh — a full root disk takes shared PG down).
# shellcheck source=bin/_disk.sh
source "$HERE/bin/_disk.sh"
hl_disk_preflight "$IMAGE_TAG"

"$HERE/bin/embedder.sh" "$EMBEDDER_IMAGE"

# Refresh secrets (a config/secret edit may have changed them; no-op if unchanged in effect).
"$HERE/bin/secrets.sh" org "$ORG"
# The org's hl-edge GitHub bearer, derived from the shared master; only with
# [deploy].github_edge = true (render.py mounts it only then).
"$HERE/bin/github-edge-token.sh" "$ORG"
# First adoption of shared Live also works for existing orgs. This narrow operation
# only creates an absent secret; it never rotates this or any other shared key. The name
# is the one this org is configured to mount ([deploy].live_secret), so an org moved to a
# versioned key gets that key created here, from the current ciphertext. live_secret.py is
# the one reader of that setting (it needs the image's Python, like the render below).
LIVE_SECRET="$(docker run --rm -v "$HERE":/ops:ro -w /ops --entrypoint python3 "$IMAGE_TAG" \
  bin/live_secret.py "$ORG")"
"$HERE/bin/secrets.sh" shared-live "$LIVE_SECRET"

# The org's artifact blob store, BEFORE render: render.py sets HL_BLOB_BUCKET only for an
# org whose keys exist, so the keys have to be there when PRESENT_SECRETS is read. A no-op
# once they are; for an org provisioned before the blob store existed, this is where it
# gets one. Fail-closed, and nothing has been migrated or rolled yet (see bin/_blob.sh).
hl_blob_ensure "$ORG" || exit 1

echo "deploying $ORG @ $IMAGE_TAG"
# Gate for the FLEET-DEFAULT webui (base.toml [fleet].webui; an org's own [deploy].webui is never
# gated): the console needs core >= main-a557b51, the first to serve /api/login-options. An org
# already running the sidecar passed this before, so a flaky probe must never take it away; an
# org without one gets it only once the running core answers 200. A new core that adds the
# route turns the webui on at the NEXT deploy (render can't probe an image that isn't up yet).
if docker service inspect "${ORG}_webui" >/dev/null 2>&1; then
  WEBUI_CORE_OK=1
elif [[ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 \
          "https://${ORG}.${DOMAIN}/api/login-options" 2>/dev/null)" == "200" ]]; then
  WEBUI_CORE_OK=1
else
  WEBUI_CORE_OK=0
fi
echo "webui core gate: HL_WEBUI_CORE_OK=$WEBUI_CORE_OK"
# Tell render.py which secrets actually exist so it never references a skipped (blank/optional)
# one — an external secret that isn't present makes `docker stack deploy` fail "secret not found".
PRESENT_SECRETS="$(docker secret ls --format '{{.Name}}' | paste -sd, -)"
# render.py needs Python 3.11+ (tomllib); the box has 3.6, so run it inside the app image (3.12).
# Mount the hl-ops root read-only at /ops for base.toml + orgs/<org>/config.toml. cd to $HERE so
# the compose's relative `./bin/hl-entry.sh` config path resolves on the HOST at deploy time.
cd "$HERE"
SPEC="$(docker run --rm -e HL_PRESENT_SECRETS="$PRESENT_SECRETS" -e HL_WEBUI_CORE_OK="$WEBUI_CORE_OK" -v "$HERE":/ops:ro -w /ops \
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
    if ! hl_oneshot db-check; then
      echo "FAILED: $ORG's schema is ahead of the baseline — see above. Nothing was touched." >&2
      exit 1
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
      -e HL_WEBUI_CORE_OK="$WEBUI_CORE_OK" \
      -v "$HERE":/ops:ro -w /ops --entrypoint python3 "$IMAGE_TAG" \
      bin/render.py "$ORG" "$IMAGE_TAG")"
  fi

  # shellcheck disable=SC2086 # newline-separated KEY=VALUE pairs, deliberately split
  export $pg_env HL_PG_PASSWORD="$pw"
  dump="$("$HERE/bin/db-backup.sh" "$ORG" "$IMAGE_TAG" | tee /dev/stderr \
          | sed -n 's/^backed up [^:]*: \([^ ]*\) .*/\1/p')"

  echo "migrating $ORG"
  if ! hl_oneshot db-upgrade; then
    # The whole series runs in ONE transaction, so the store is unchanged and the dump is
    # untouched insurance rather than something to restore. Say so, or the next operator
    # reaches for db-restore.sh on a database that never moved.
    echo "FAILED: migration failed; the store is unchanged (the upgrade is one transaction)." >&2
    exit 1
  fi
  # From here the previous image no longer fits the store, which is what flips the trap
  # above from "restore it" to "roll forward".
  migrated=1
fi

# A roll can come back green without having rolled. Swarm pulls the image on the node the
# task lands on; when that pull dies mid-layer (ghcr over IPv6: `failed to copy: read tcp`)
# the new task is rejected, failure_action=rollback reverts the service, and
# `stack deploy --detach=false` still exits 0 with the PREVIOUS task converged — which then
# passes the smoke below. So ask swarm what it ended up running, and roll again when the
# only thing that went wrong is that the image never reached the node.
running_image() {
  docker service inspect "${ORG}_core" \
    --format '{{.Spec.TaskTemplate.ContainerSpec.Image}}|{{if .UpdateStatus}}{{.UpdateStatus.State}}{{end}}'
}
pull_failed() {
  local image error
  while IFS='|' read -r image error; do
    [[ "$image" == "$IMAGE_TAG" || "$image" == "$IMAGE_TAG@"* ]] || continue
    [[ "$error" =~ failed\ to\ copy|No\ such\ image|i/o\ timeout|connection\ reset|TLS\ handshake\ timeout|unexpected\ EOF ]] \
      && return 0
  done < <(docker service ps "${ORG}_core" --no-trunc --format '{{.Image}}|{{.Error}}' 2>/dev/null)
  return 1
}
attempts="${HL_DEPLOY_ROLL_ATTEMPTS:-3}"
for attempt in $(seq 1 "$attempts"); do
  printf '%s' "$SPEC" \
    | docker stack deploy --with-registry-auth --detach=false --prune -c - "$ORG"
  rolled=1
  IFS='|' read -r image state < <(running_image) || true
  if [[ "$image" == "$IMAGE_TAG" || "$image" == "$IMAGE_TAG@"* ]] \
      && [[ "$state" != rollback_* && "$state" != paused ]]; then
    break
  fi
  # Only a reverted roll is retried. A paused one (the downtime path renders with rollback
  # off) still has the new spec and needs a human, and re-applying it would not resume it.
  if (( attempt < attempts )) && [[ "$state" == rollback_* ]] && pull_failed; then
    echo "roll $attempt/$attempts: $IMAGE_TAG never reached the node, swarm reverted; rolling again" >&2
    sleep 20
    continue
  fi
  echo "FAILED: ${ORG}_core is on ${image:-<none>} (update ${state:-unknown}), not $IMAGE_TAG" >&2
  docker service ps "${ORG}_core" --no-trunc --format '  {{.Image}} {{.CurrentState}} {{.Error}}' \
    2>/dev/null | head -5 >&2 || true
  if (( downtime == 1 )); then
    echo "Auto-rollback is off for this release and the schema has moved: roll FORWARD." >&2
    [[ -n "$dump" ]] && echo "pre-migration dump: bin/db-restore.sh $ORG $dump" >&2
  fi
  exit 1
done

# The webui gate above probes the core that was running BEFORE this roll. A brand-new org has
# none, so its first deploy always rolled without the fleet webui and needed a second deploy.
# Once this deploy's core is healthy, re-run the gate and attach the webui in the same deploy.
# The re-roll leaves core untouched (same image, same spec); a webui that will not come up is
# reported but never fails (or blocks) a deploy whose core is healthy: provision.sh still has to
# bootstrap the first admin after this, and a stuck roll would hold the fleet mutex.
attach_fleet_webui() {
  (( WEBUI_CORE_OK == 0 )) || return 0
  [[ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 \
        "https://${ORG}.${DOMAIN}/api/login-options" 2>/dev/null)" == "200" ]] || return 0
  local spec rollback_env=()
  (( downtime == 1 )) && rollback_env=(-e HL_DEPLOY_NO_ROLLBACK=1)
  spec="$(docker run --rm -e HL_PRESENT_SECRETS="$PRESENT_SECRETS" \
    ${rollback_env[@]+"${rollback_env[@]}"} -e HL_WEBUI_CORE_OK=1 \
    -v "$HERE":/ops:ro -w /ops --entrypoint python3 "$IMAGE_TAG" \
    bin/render.py "$ORG" "$IMAGE_TAG")" \
    || { echo "WARNING: webui render failed; core is healthy, redeploy to retry" >&2; return 0; }
  printf '%s' "$spec" | grep -q '"webui": {' || return 0
  echo "core now serves /api/login-options: attaching the fleet webui"
  # --detach=true: an unschedulable webui must not hang here; the health loop below is the bound.
  printf '%s' "$spec" \
    | docker stack deploy --with-registry-auth --detach=true --prune -c - "$ORG" \
    || { echo "WARNING: webui roll failed; core is healthy, redeploy to retry" >&2; return 0; }
  for _ in $(seq 1 30); do
    if curl -fsS --max-time 5 "https://${ORG}.${DOMAIN}/__webui/health" >/dev/null 2>&1; then
      echo "webui attached"; return 0
    fi
    sleep 5
  done
  echo "WARNING: webui never answered /__webui/health; core is healthy, redeploy to retry" >&2
}

# Smoke: readiness must include the org's operational Postgres connection. /healthz is
# dependency-free liveness and can stay green while every authenticated route is blocked.
url="https://${ORG}.${DOMAIN}/readyz"
echo "smoke: $url"
# With the webui sidecar ([deploy].webui) the host's catch-all is the webui, so also prove a
# console path reaches it — /readyz alone would pass with the webui router broken.
webui_url=""
if printf '%s' "$SPEC" | grep -q '"webui": {'; then
  webui_url="https://${ORG}.${DOMAIN}/__webui/health"
  echo "smoke: $webui_url"
fi
for i in $(seq 1 30); do
  if curl -fsS --max-time 5 "$url" >/dev/null 2>&1 \
      && { [[ -z "$webui_url" ]] || curl -fsS --max-time 5 "$webui_url" >/dev/null 2>&1; }; then
    echo "healthy"
    attach_fleet_webui
    exit 0
  fi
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
