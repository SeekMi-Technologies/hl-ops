#!/usr/bin/env bash
set -euo pipefail

[[ "$GITHUB_REF_NAME" == ops/slack-managed-onboarding && "$TARGET_ORG" == slackonboardtest ]]
[[ "$CORE_IMAGE" == ghcr.io/seekmi-technologies/hidden-layer@sha256:0281e4de78e889eefa3b521e3a5b554eefe76e6d2d90b7808c14599c5dccc1d4 ]]
[[ "$GITHUB_RUN_ID" =~ ^[0-9]+$ && "$GITHUB_RUN_ATTEMPT" =~ ^[0-9]+$ && -n "$PILOT_SOPS" ]]

umask 077
key="$(mktemp)"
trap 'rm -f "$key" pilot-credentials.enc' EXIT
printf '%s\n' "$SSH_KEY" > "$key"
printf '%s\n' "$PILOT_SOPS" > pilot-credentials.enc
unset SSH_KEY PILOT_SOPS

bundle="/opt/hl-fleet/slack-onboarding/runs/${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
ssh_command=(ssh -i "$key" -o StrictHostKeyChecking=accept-new -o BatchMode=yes -o ConnectTimeout=15
    -o ServerAliveInterval=15 -o ServerAliveCountMax=3 "$SSH_USER@$SSH_HOST")
select_fleetbot='set -eu
sid=$(docker service inspect --format "{{.ID}}" fleetbot_bot)
tid=$(docker service ps --no-trunc --filter desired-state=running --format "{{.ID}}" fleetbot_bot)
test -n "$tid"
test "$(printf "%s\n" "$tid" | wc -l)" -eq 1
test "$(docker inspect --type task --format "{{.Status.State}}" "$tid")" = running
test "$(docker inspect --type task --format "{{.ServiceID}}" "$tid")" = "$sid"
cid=$(docker inspect --type task --format "{{.Status.ContainerStatus.ContainerID}}" "$tid")
test "$(docker inspect --format "{{.State.Running}}" "$cid")" = true'

tar -cf - base.toml .sops.yaml bin orgs/*/config.toml orgs/slackonboardtest/secrets.enc \
    .github/scripts/public-phone-operator.py \
    services/slack-onboarding pilot-credentials.enc \
    | timeout 120 "${ssh_command[@]}" "$select_fleetbot
      docker exec \"\$cid\" sh -c 'umask 077; mkdir -p \"\$1\"' _ '$bundle'
      docker exec -i \"\$cid\" tar -xf - -C '$bundle'"

timeout 1950 "${ssh_command[@]}" "$select_fleetbot
  docker exec -w '$bundle' \"\$cid\" flock -w 900 /opt/hl-fleet/.fleet-op.lock \
    env HL_FLEET_LOCK_HELD=1 python3 services/slack-onboarding/deploy-pilot.py"
