#!/usr/bin/env bash
set -euo pipefail
args="'$MODE'"
case "$MODE" in
  core-upgrade)
    [[ "$GITHUB_REF_NAME" == test/ola42-slack-email-rollout ||
       "$GITHUB_REF_NAME" == test/ola42-slack-s3-cards ]]
    [[ "$CANDIDATE_IMAGE" =~ ^ghcr\.io/seekmi-technologies/hidden-layer@sha256:[a-f0-9]{64}$ ]]
    [[ "$CANDIDATE_BUILD" =~ ^[a-f0-9]{40}$ ]]
    if [[ "$GITHUB_REF_NAME" == test/ola42-slack-s3-cards ]]; then
      [[ "$CANDIDATE_BUILD" == a4afcd8ee0cce1d9865241d11a8f20799265db2f ]]
    fi
    args+=" '$CANDIDATE_IMAGE' '$CANDIDATE_BUILD'"
    ;;
  recap-upgrade)
    [[ "$GITHUB_REF_NAME" == test/ola42-slack-recap ]]
    [[ "$CANDIDATE_IMAGE" =~ ^ghcr\.io/seekmi-technologies/hidden-layer@sha256:[a-f0-9]{64}$ ]]
    [[ "$CANDIDATE_BUILD" == acfb5c6e757b854ad43647bcb108a0381ab68013 ]]
    args+=" '$CANDIDATE_IMAGE' '$CANDIDATE_BUILD'"
    ;;
  account-onboarding-inspect)
    [[ "$GITHUB_REF_NAME" == ops/ola42-slack-account-onboarding ]]
    ;;
  marketplace-check|marketplace-switch)
    [[ "$GITHUB_REF_NAME" == ops/stevin-marketplace-ola42 && -n "$MARKETPLACE_SOPS" ]]
    ;;
  account-onboarding-upgrade)
    [[ "$GITHUB_REF_NAME" == ops/ola42-slack-account-onboarding ]]
    [[ "$CANDIDATE_IMAGE" =~ ^ghcr\.io/seekmi-technologies/hidden-layer@sha256:[a-f0-9]{64}$ ]]
    [[ "$CANDIDATE_BUILD" =~ ^[a-f0-9]{40}$ ]]
    [[ "$CANDIDATE_WEBUI" =~ ^ghcr\.io/seekmi-technologies/stevin-webui@sha256:[a-f0-9]{64}$ ]]
    args+=" '$CANDIDATE_IMAGE' '$CANDIDATE_BUILD' '$CANDIDATE_WEBUI'"
    ;;
  admin-sign-in-check|bot-token-revoke|bot-token-replace)
    [[ "$GITHUB_REF_NAME" == test/ola42-slack-email-rollout ]]
    ;;
  card-diagnose)
    [[ "$GITHUB_REF_NAME" == test/ola42-slack-s3-cards ]]
    ;;
  preflight|prepare|core|core-check|edge|route|verify|pause|dedupe-replay|outbox-probe|approval-prepare|approval-audit)
    [[ "$GITHUB_REF_NAME" == test/ola42-slack-acceptance ]]
    ;;
  *) exit 2 ;;
esac
[[ "$GITHUB_RUN_ID" =~ ^[0-9]+$ && "$GITHUB_RUN_ATTEMPT" =~ ^[0-9]+$ ]]
bundle="/opt/hl-fleet/slack-acceptance/runs/${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
umask 077
printf '%s\n' "$SSH_KEY" > key
trap 'rm -f key slack-credentials.enc' EXIT
if [[ "$MODE" == prepare ]]; then
  [[ -n "$CREDENTIALS_SOPS" ]]
  install -m600 /dev/stdin slack-credentials.enc <<< "$CREDENTIALS_SOPS"
elif [[ "$MODE" == bot-token-replace ]]; then
  [[ -n "$BOT_TOKEN_REPLACEMENT_SOPS" ]]
  install -m600 /dev/stdin slack-credentials.enc <<< "$BOT_TOKEN_REPLACEMENT_SOPS"
elif [[ "$MODE" == marketplace-check || "$MODE" == marketplace-switch ]]; then
  install -m600 /dev/stdin slack-credentials.enc <<< "$MARKETPLACE_SOPS"
else
  install -m600 /dev/null slack-credentials.enc
fi
SSH=(ssh -i key -o StrictHostKeyChecking=accept-new -o BatchMode=yes -o ConnectTimeout=15 \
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
tar -cf - base.toml .sops.yaml bin bot shared orgs services/slack-acceptance \
  .github/scripts/slack-acceptance.py .github/scripts/ola42-account-onboarding.py \
  .github/scripts/public-phone-operator.py .github/scripts/stevin-marketplace-ola42.py slack-credentials.enc \
  | timeout 120 "${SSH[@]}" "$SELECT
    docker exec \"\$cid\" mkdir -p '$bundle'
    docker exec -i \"\$cid\" tar -xf - -C '$bundle'"
timeout 2400 "${SSH[@]}" "$SELECT
  docker exec \"\$cid\" python3 '$bundle/.github/scripts/slack-acceptance.py' $args"
