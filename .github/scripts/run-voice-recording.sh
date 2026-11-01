#!/usr/bin/env bash
set -euo pipefail
[[ "$MODE" == audit || "$MODE" == enable || "$MODE" == lock ]]
[[ -z "$ORG" || "$ORG" =~ ^[a-z][a-z0-9]*$ ]]
[[ -z "$EXPECTED" || "$EXPECTED" =~ ^ghcr\.io/seekmi-technologies/hidden-layer(:[A-Za-z0-9_.-]+)?@sha256:[a-f0-9]{64}$ ]]
[[ -z "$CANDIDATE" || "$CANDIDATE" =~ ^ghcr\.io/seekmi-technologies/hidden-layer(:[A-Za-z0-9_.-]+)?@sha256:[a-f0-9]{64}$ ]]
[[ -z "$BUILD" || "$BUILD" =~ ^[a-f0-9]{40}$ ]]
[[ "$MODE" != enable || ( -n "$ORG" && -n "$EXPECTED" ) ]]
bundle="/opt/hl-fleet/voice-recording/${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
install -m600 /dev/stdin key <<< "$SSH_KEY"
trap 'rm -f key' EXIT
SSH=(ssh -i key -o StrictHostKeyChecking=accept-new -o BatchMode=yes -o ConnectTimeout=15 \
     -o ServerAliveInterval=15 -o ServerAliveCountMax=3 "$SSH_USER@$SSH_HOST")
if [[ "$MODE" == audit ]]; then
  timeout 45 "${SSH[@]}" 'python3 -' < .github/scripts/fleet-lock-info.py
fi
if [[ "$MODE" == lock ]]; then
  timeout 60 "${SSH[@]}" 'set -eu
    image=$(docker service inspect --format "{{.Spec.TaskTemplate.ContainerSpec.Image}}" fleetbot_bot)
    test -n "$image"
    docker run --rm -i --read-only --network none --pid host --cap-drop ALL \
      --security-opt no-new-privileges=true \
      --mount type=bind,src=/opt/hl-fleet/.fleet-op.lock,dst=/opt/hl-fleet/.fleet-op.lock,readonly \
      -e FLEET_LOCK_SCAN_FDS=1 --entrypoint python3 "$image" -' < .github/scripts/fleet-lock-info.py
  exit 0
fi
SELECT='set -eu
tid=$(docker service ps --no-trunc --filter desired-state=running --format "{{.ID}}" fleetbot_bot)
test -n "$tid"; test "$(printf "%s\n" "$tid" | wc -l)" -eq 1
test "$(docker inspect --type task --format "{{.Status.State}}" "$tid")" = running
cid=$(docker inspect --type task --format "{{.Status.ContainerStatus.ContainerID}}" "$tid")
test "$(docker inspect --format "{{.State.Running}}" "$cid")" = true
'
tar -cf - base.toml .sops.yaml bin bot shared orgs .github/scripts/voice-recording.py .github/scripts/verify-public-audio.py \
  | timeout 120 "${SSH[@]}" "$SELECT
      docker exec \"\$cid\" mkdir -p '$bundle'
      docker exec -i \"\$cid\" tar -xf - -C '$bundle'"
timeout 1500 "${SSH[@]}" "$SELECT
  docker exec -i \"\$cid\" python3 '$bundle/.github/scripts/voice-recording.py' '$MODE' \
    --org '$ORG' --expected '$EXPECTED' --image '$CANDIDATE' --build '$BUILD'"
