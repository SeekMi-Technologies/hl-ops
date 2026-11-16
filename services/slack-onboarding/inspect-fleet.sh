#!/usr/bin/env bash
# Inspect only the intended pilot and report credential presence, never their values.
set -euo pipefail
[[ "${GITHUB_REF_NAME:-}" == ops/slack-managed-onboarding ]]
[[ "${TARGET_ORG:-}" == slackonboardtest ]]
[[ -n "${SSH_KEY:-}" && -n "${SSH_HOST:-}" && -n "${SSH_USER:-}" ]]
key="$(mktemp)"
trap 'rm -f "$key"' EXIT
install -m600 /dev/stdin "$key" <<< "$SSH_KEY"
ssh -i "$key" -o StrictHostKeyChecking=accept-new -o BatchMode=yes \
    -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=3 \
    "$SSH_USER@$SSH_HOST" 'bash -s' <<'REMOTE'
set -euo pipefail
core=slackonboardtest_core
docker service inspect "$core" --format 'core={{.Spec.TaskTemplate.ContainerSpec.Image}}'
docker service ps "$core" --filter desired-state=running --format 'worker={{.Node}} state={{.CurrentState}}'
for service in slackonboardtest_webui slackonboardedge_edge slackonboardedge_route-db; do
  if docker service inspect "$service" >/dev/null 2>&1; then
    docker service inspect "$service" --format '{{.Spec.Name}}={{.Spec.TaskTemplate.ContainerSpec.Image}}'
  else
    printf '%s is absent\n' "$service"
  fi
done
for slot in slackonboardtest_slack_client_id slackonboardtest_slack_client_secret \
            slackonboardtest_slack_edge_key slackonboardtest_resource_secret_key \
            slackonboardedge_signing_secret slackonboardedge_route_db_password; do
  if docker secret inspect "$slot" --format '{{.ID}}' >/dev/null 2>&1; then
    printf '%s is present\n' "$slot"
  else
    printf '%s is absent\n' "$slot"
  fi
done
REMOTE
