#!/usr/bin/env bash
# Dispatch a single approved operator mode in a separate host-bind bundle.
set -euo pipefail
[[ "$GITHUB_REF_NAME" == ops/public-phone-demo || "$GITHUB_REF_NAME" == ops/public-phone-rollout ]]
[[ "$ORG" == stevinhk || "$ORG" == stevinus ]]
[[ "$MODE" == prepare || "$MODE" == preflight || "$MODE" == provision || "$MODE" == router || "$MODE" == verify || "$MODE" == inspect || "$MODE" == upgrade || "$MODE" == probe ]]
[[ "$IMAGE_TAG" =~ ^ghcr\.io/seekmi-technologies/hidden-layer@sha256:[a-f0-9]{64}$ ]]
[[ "$BUILD_SHA" =~ ^[a-f0-9]{40}$ ]]
[[ -z "${EXPECTED_IMAGE:-}" || "$EXPECTED_IMAGE" =~ ^ghcr\.io/seekmi-technologies/hidden-layer(@sha256:|:[A-Za-z0-9_.-]+@sha256:)[a-f0-9]{64}$ ]]
[[ "$MODE" != upgrade || -n "${EXPECTED_IMAGE:-}" ]]
ROOT_REMOTE="/opt/hl-fleet/public-phone/${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
install -m600 /dev/stdin key <<< "$SSH_KEY"
trap 'rm -f key' EXIT
SSH=(ssh -i key -o StrictHostKeyChecking=accept-new -o BatchMode=yes -o ConnectTimeout=15 "$SSH_USER@$SSH_HOST")
# Select the one desired-running operator task, never a stale stopped container.
SELECT='set -eu
sid=$(docker service inspect --format "{{.ID}}" fleetbot_bot)
tid=$(docker service ps --no-trunc --filter desired-state=running --format "{{.ID}}" fleetbot_bot)
test -n "$tid"; test "$(printf "%s\n" "$tid" | wc -l)" -eq 1
test "$(docker inspect --type task --format "{{.Status.State}}" "$tid")" = running
test "$(docker inspect --type task --format "{{.ServiceID}}" "$tid")" = "$sid"
cid=$(docker inspect --type task --format "{{.Status.ContainerStatus.ContainerID}}" "$tid")
test "$(docker inspect --format "{{.State.Running}}" "$cid")" = true
'
tar -cf - base.toml .sops.yaml bin bot shared orgs services/public-sip .github/scripts/public-phone-operator.py .github/scripts/probe-public-phone.py \
  | timeout 120 "${SSH[@]}" "$SELECT
      docker exec \"\$cid\" mkdir -p '$ROOT_REMOTE'
      docker exec -i \"\$cid\" tar -xf - -C '$ROOT_REMOTE'"
RUN="${SELECT}
docker exec -i \"\$cid\" python3 '$ROOT_REMOTE/.github/scripts/public-phone-operator.py' '$MODE' '$ORG' '$IMAGE_TAG' '$BUILD_SHA' --expected-image '${EXPECTED_IMAGE:-}'"
if [[ "$MODE" == upgrade ]]; then
  RUN="${SELECT}
docker exec -i \"\$cid\" bash -c 'set -euo pipefail; source $ROOT_REMOTE/bin/_flock.sh; test \"\${HL_FLEET_LOCK_HELD:-}\" = 1; exec python3 $ROOT_REMOTE/.github/scripts/public-phone-operator.py upgrade $ORG $IMAGE_TAG $BUILD_SHA --expected-image $EXPECTED_IMAGE'"
fi
if [[ "$MODE" == prepare ]]; then
  timeout 180 "${SSH[@]}" "$RUN" > "orgs/$ORG/secrets.enc.next"
  test -s "orgs/$ORG/secrets.enc.next"
  mv "orgs/$ORG/secrets.enc.next" "orgs/$ORG/secrets.enc"
elif [[ "$MODE" == probe ]]; then
  timeout 720 "${SSH[@]}" "$RUN"
elif [[ "$MODE" == preflight || "$MODE" == verify || "$MODE" == inspect ]]; then
  timeout 180 "${SSH[@]}" "$RUN"
else
  python3 - <<'PY' | timeout 2400 "${SSH[@]}" "$RUN"
import json, os
print(json.dumps({key: os.environ[key] for key in ('GHCR_USER', 'GHCR_TOKEN')}))
PY
fi
