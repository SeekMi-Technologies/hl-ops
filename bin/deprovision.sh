#!/usr/bin/env bash
# Offboard ONE org — the reverse of provision.sh. Idempotent: every step tolerates
# already-deleted resources, so re-running after a partial failure resumes where it
# stopped. Derives everything from the slug — needs nothing from orgs/<org>/, so it
# works even after the org's git dir is gone (the bot removes that dir separately).
#
# Removes: the org's swarm stack (core service + backend overlay + stack-owned entry
# configs), all <org>_* docker secrets, orphaned <org>_hl_entry_* configs, and the
# hl_<org> database + <org> role on the shared PG, and the org's artifact blob store
# (Contabo user hl-<org> + bucket hl-<org>; needs CONTABO_* — see bin/blobstore.py).
# Releases its Slack workspace first (bin/slack-release.sh: app uninstall + hl-edge route).
# Does NOT touch: git (the bot commits the orgs/<org> removal), wildcard DNS/cert,
# traefik, embedder, shared secrets, hl-data/traefik-public networks.
#
# Prereqs (env): PG_ADMIN_URL = postgres://<admin>@<shared-pg-host>:<port>/postgres
#   (superuser — the only role allowed to DROP DATABASE). Run on a swarm manager.
#
#   deprovision.sh <org>
set -euo pipefail
ORG="${1:?usage: deprovision.sh <org>}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# One mutex for all fleet-mutating ops (fleet bot / CD / CI) — see bin/_flock.sh.
# shellcheck source=bin/_flock.sh
source "$HERE/bin/_flock.sh"
# The bot's delete flow rejects reserved slugs; this entry point must too — it is
# callable without the bot.
# shellcheck source=bin/_reserved.sh
source "$HERE/bin/_reserved.sh"
hl_refuse_reserved "$ORG"
: "${PG_ADMIN_URL:?set PG_ADMIN_URL to the shared-PG superuser URL}"
DB="hl_${ORG}"

# 0. Slack, while the core can still uninstall its own app: once the stack is gone only the
#    route-db fallback can release the workspace for another org.
bash "$HERE/bin/slack-release.sh" "$ORG"

# 1. Stack teardown. `docker stack rm` is async — swarm refuses to remove a secret that
#    is still mounted, so wait until the stack's services AND containers are gone.
if docker stack ps "$ORG" >/dev/null 2>&1; then
  echo "removing stack $ORG"
  docker stack rm "$ORG"
else
  echo "stack $ORG already gone"
fi
echo "waiting for stack teardown"
for i in $(seq 1 60); do
  svcs="$(docker service ls -q --filter "label=com.docker.stack.namespace=$ORG")"
  ctrs="$(docker ps -q --filter "label=com.docker.stack.namespace=$ORG")"
  [[ -z "$svcs" && -z "$ctrs" ]] && break
  [[ "$i" == 60 ]] && { echo "stack $ORG still tearing down after 120s" >&2; exit 1; }
  sleep 2
done
# Usually removed with the stack; tolerate the slow-network-reaper race.
docker network rm "${ORG}_backend" >/dev/null 2>&1 || true

# 1b. The org's artifact blob store, IMMEDIATELY (no grace period — same as the DB below):
#     its Contabo user first (S3 keys revoked within ~10 s), then the bucket, emptied and
#     deleted. Without the operator's CONTABO_* credentials this refuses when the org has
#     blob keys — dropping the org while its files stay behind is the one outcome to avoid.
if python3 "$HERE/bin/blobstore.py" configured; then
  python3 "$HERE/bin/blobstore.py" teardown "$ORG"
elif docker secret inspect "${ORG}_blob_access_key" >/dev/null 2>&1; then
  echo "$ORG has a blob store but CONTABO_* is not set — refusing to orphan its bucket" >&2
  exit 1
else
  echo "no blob store for $ORG"
fi

# 2. Per-org docker secrets (external — stack rm never touches them) plus any orphaned
#    entry configs from pre-stack-rm deploys. Slugs contain no '_', so ^${ORG}_ can
#    never match another org's resources or the bare-named shared secrets.
echo "removing secrets for $ORG"
for s in $(docker secret ls --format '{{.Name}}' | grep -E "^${ORG}_" || true); do
  docker secret rm "$s" >/dev/null   # fatal if still mounted — retry after teardown
  echo "  removed secret $s"
done
for c in $(docker config ls --format '{{.Name}}' | grep -E "^${ORG}_hl_entry_" || true); do
  docker config rm "$c" >/dev/null
  echo "  removed config $c"
done

# 3. Database + role. WITH (FORCE) kicks any straggler connections (PG 13+; the shared
#    server is pg16) — no separate pg_terminate_backend pass needed.
if psql "$PG_ADMIN_URL" -tAc "SELECT 1 FROM pg_database WHERE datname='${DB}'" | grep -q 1; then
  echo "dropping database $DB"
  psql "$PG_ADMIN_URL" -v ON_ERROR_STOP=1 -c "DROP DATABASE \"${DB}\" WITH (FORCE);"
else
  echo "database $DB already gone"
fi
echo "dropping role $ORG"
psql "$PG_ADMIN_URL" -v ON_ERROR_STOP=1 -c "DROP ROLE IF EXISTS \"${ORG}\";"

echo "deprovisioned $ORG"
