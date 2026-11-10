#!/usr/bin/env bash
set -euo pipefail
[[ "$GITHUB_REF_NAME" == test/slack-email-first-sign-in ]]
[[ "$GITHUB_RUN_ID" =~ ^[0-9]+$ && "$GITHUB_RUN_ATTEMPT" =~ ^[0-9]+$ ]]
[[ "$IMAGE" =~ ^ghcr\.io/seekmi-technologies/hidden-layer@sha256:[a-f0-9]{64}$ ]]
MAILBOX="$(jq -er '.inputs.slack_email_mailbox' "$GITHUB_EVENT_PATH")"
[[ -n "$MAILBOX" && -n "$TEST_APP_CIPHERTEXT" ]]

bundle="/opt/hl-fleet/slack-email-acceptance/runs/${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
scratch="$(mktemp -d)"
trap 'rm -rf -- "$scratch"' EXIT
install -m600 /dev/stdin "$scratch/key" <<< "$SSH_KEY"
install -m600 /dev/stdin "$scratch/test-app.enc" <<< "$TEST_APP_CIPHERTEXT"
SSH=(ssh -i "$scratch/key" -o StrictHostKeyChecking=accept-new -o BatchMode=yes -o ConnectTimeout=15 \
     -o ServerAliveInterval=15 -o ServerAliveCountMax=3 "$SSH_USER@$SSH_HOST")
SELECT='set -eu
sid=$(docker service inspect --format "{{.ID}}" fleetbot_bot)
tid=$(docker service ps --no-trunc --filter desired-state=running --format "{{.ID}}" fleetbot_bot)
test -n "$tid"; test "$(printf "%s\n" "$tid" | wc -l)" -eq 1
test "$(docker inspect --type task --format "{{.Status.State}}" "$tid")" = running
test "$(docker inspect --type task --format "{{.ServiceID}}" "$tid")" = "$sid"
cid=$(docker inspect --type task --format "{{.Status.ContainerStatus.ContainerID}}" "$tid")
test "$(docker inspect --format "{{.State.Running}}" "$cid")" = true
'
tar -cf - base.toml docker-stack.tmpl.yml .sops.yaml bin bot shared orgs \
  .github/scripts/public-phone-operator.py .github/scripts/slack-email-acceptance.py \
  -C "$scratch" test-app.enc \
  | timeout 120 "${SSH[@]}" "$SELECT
      docker exec \"\$cid\" sh -c 'umask 077; mkdir -p \"\$1\"' sh '$bundle'
      docker exec -i \"\$cid\" tar -xf - -C '$bundle'"

printf '%s\n' "$MAILBOX" | timeout 2400 "${SSH[@]}" "$SELECT
    trap 'docker exec \"\$cid\" rm -f -- $bundle/test-app.enc' EXIT
    docker exec -i \"\$cid\" python3 '$bundle/.github/scripts/slack-email-acceptance.py' '$IMAGE'"
