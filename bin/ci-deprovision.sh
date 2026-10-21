#!/usr/bin/env bash
# Runs ON the manager (the deprovision workflow SSHes in and calls this). Finishes one
# org's teardown INSIDE the fleetbot container — the only place with everything
# deprovision.sh needs: psql/docker/boto3 + the fleetbot_pg_admin_url and
# fleetbot_contabo_env secrets. Idempotent, so it also resumes a delete that died
# mid-run (e.g. the bot's deprovision exiting on a blobstore error).
#
#   ci-deprovision.sh <org>
set -euo pipefail
ORG="${1:?usage: ci-deprovision.sh <org>}"
[[ "$ORG" =~ ^[a-z][a-z0-9-]{1,30}$ ]] || { echo "bad slug '$ORG'" >&2; exit 2; }
# Shared fleet infrastructure, never an org (bot/orggen.py RESERVED). Checked here too —
# deprovision.sh re-checks — so a stray `org=traefik` dies before any side effect.
case " traefik embedder shared base bot hl www api main fleetbot postgres pgvector " in
  *" $ORG "*) echo "refusing: '$ORG' is reserved fleet infrastructure" >&2; exit 2 ;;
esac

BOT="$(docker ps -q -f "label=com.docker.swarm.service.name=${HL_FLEETBOT_SERVICE:-fleetbot_bot}" | head -1)"
[[ -n "$BOT" ]] || { echo "no fleetbot container on this node" >&2; exit 1; }

# The bot's checkout (/opt/hl-fleet/hl-ops, a host bind) lags until its next op — give
# it THIS checkout's scripts. docker cp writes into the bind mount regardless of the
# host files' ownership. The bot's next gitops.refresh resets the checkout, so this
# patch is temporary.
for f in bin/blobstore.py bin/deprovision.sh bin/_flock.sh; do
  docker cp "$HOME/hl-ops/$f" "$BOT:/opt/hl-fleet/hl-ops/$f"
done

docker exec "$BOT" sh -c '
  set -e
  export PG_ADMIN_URL="$(cat /run/secrets/fleetbot_pg_admin_url)"
  export CONTABO_ENV_FILE=/run/secrets/fleetbot_contabo_env
  bash /opt/hl-fleet/hl-ops/bin/deprovision.sh "$0"
' "$ORG"

# Verify nothing is left: services, secrets, entry configs, the database.
docker exec "$BOT" sh -c '
  set -e
  export PG_ADMIN_URL="$(cat /run/secrets/fleetbot_pg_admin_url)"
  org="$0"; leftover=0
  if docker service ls -q --filter "label=com.docker.stack.namespace=$org" | grep -q .; then
    echo "LEFTOVER: $org services still exist"; leftover=1
  fi
  if docker secret ls --format "{{.Name}}" | grep -E "^${org}_"; then
    echo "LEFTOVER: secrets above"; leftover=1
  fi
  if docker config ls --format "{{.Name}}" | grep -E "^${org}_hl_entry_"; then
    echo "LEFTOVER: configs above"; leftover=1
  fi
  if psql "$PG_ADMIN_URL" -tAc "SELECT 1 FROM pg_database WHERE datname='"'"'hl_${org}'"'"'" | grep -q 1; then
    echo "LEFTOVER: database hl_$org"; leftover=1
  fi
  [ "$leftover" = 0 ] && echo "deprovision of $org verified clean"
' "$ORG"
