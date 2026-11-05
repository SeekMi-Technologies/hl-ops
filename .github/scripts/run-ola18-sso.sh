#!/usr/bin/env bash
# Separate host-bind operator bundle; only the approved OLA-18 org may be provisioned.
set -euo pipefail
[[ "$MODE" == preflight || "$MODE" == provision ]]
if [[ "$MODE" == provision ]]; then
  [[ "$IMAGE_TAG" =~ ^ghcr\.io/seekmi-technologies/hidden-layer@sha256:[a-f0-9]{64}$ ]]
  [[ "$BUILD_SHA" =~ ^[a-f0-9]{40}$ ]]
fi
ROOT_REMOTE="/opt/hl-fleet/ola18/${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
install -m600 /dev/stdin key <<< "$SSH_KEY"
trap 'rm -f key' EXIT
SSH=(ssh -i key -o ServerAliveInterval=30 -o ServerAliveCountMax=10 -o StrictHostKeyChecking=accept-new -o BatchMode=yes -o ConnectTimeout=15 "$SSH_USER@$SSH_HOST")
SELECT='set -eu
sid=$(docker service inspect --format "{{.ID}}" fleetbot_bot)
tid=$(docker service ps --no-trunc --filter desired-state=running --format "{{.ID}}" fleetbot_bot)
test -n "$tid"; test "$(printf "%s\n" "$tid" | wc -l)" -eq 1
test "$(docker inspect --type task --format "{{.Status.State}}" "$tid")" = running
test "$(docker inspect --type task --format "{{.ServiceID}}" "$tid")" = "$sid"
cid=$(docker inspect --type task --format "{{.Status.ContainerStatus.ContainerID}}" "$tid")
test "$(docker inspect --format "{{.State.Running}}" "$cid")" = true
'
tar -cf - base.toml .sops.yaml bin bot shared orgs .github/scripts/public-phone-operator.py .github/scripts/ola18-operator.py \
  | timeout 120 "${SSH[@]}" "$SELECT
      docker exec \"\$cid\" mkdir -p '$ROOT_REMOTE'
      docker exec -i \"\$cid\" tar -xf - -C '$ROOT_REMOTE'"
RUN="${SELECT}
docker exec -i \"\$cid\" python3 '$ROOT_REMOTE/.github/scripts/ola18-operator.py' '$MODE' '$IMAGE_TAG' '$BUILD_SHA'"
if [[ "$MODE" == preflight ]]; then
  timeout 240 "${SSH[@]}" "$RUN"
else
  python3 - <<'PY' | timeout 2400 "${SSH[@]}" "$RUN"
import json, os
print(json.dumps({key:os.environ[key] for key in ('GHCR_USER','GHCR_TOKEN')}))
PY
fi
