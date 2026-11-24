#!/usr/bin/env bash
# Release ONE org's Slack workspace before its stack goes (deprovision.sh step 0).
#   1. Best effort: `hl slack-uninstall` inside the org's running core — removes the app
#      from the workspace and releases the hl-edge route with the org's own route key.
#      Cores run on workers, so this ssh-es to the task's node (the fleet bot's node key).
#      An older image without the command, or a core that is already down, only warns.
#   2. Always: mark every route still active for https://<org>.<domain> revoked directly
#      in hl-edge's route-db (manager-pinned), so a dead core never leaves a workspace
#      bound to an org that no longer exists. Refuses when hl-edge is deployed but its
#      route-db is not running here — deprovision.sh is idempotent, so a retry resumes.
#
#   slack-release.sh <org>
set -euo pipefail
ORG="${1:?usage: slack-release.sh <org>}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
[[ "$ORG" =~ ^[a-z][a-z0-9-]{1,30}$ ]] || { echo "bad slug '$ORG'" >&2; exit 2; }
DOMAIN="$(sed -nE 's/^HL_SSO_BROKER_ORG_BASE_DOMAIN *= *"([^"]+)".*/\1/p' "$HERE/base.toml" | head -1)"
[[ "$DOMAIN" =~ ^[a-z0-9.-]+$ ]] || { echo "no HL_SSO_BROKER_ORG_BASE_DOMAIN in base.toml" >&2; exit 1; }
SSH_KEY="${HL_NODE_SSH_KEY:-/run/secrets/fleetbot_node_ssh_key}"

echo "releasing slack for $ORG"
uninstall_in_core() {
  local task node cid addr
  task="$(docker service ps "${ORG}_core" --no-trunc --filter desired-state=running \
    --format '{{.ID}}' 2>/dev/null | head -1)"
  [[ -n "$task" ]] || { echo "  no running core"; return 1; }
  node="$(docker inspect --type task --format '{{.NodeID}}' "$task")"
  cid="$(docker inspect --type task --format '{{.Status.ContainerStatus.ContainerID}}' "$task")"
  addr="$(docker node inspect --format '{{.Status.Addr}}' "$node")"
  [[ -n "$cid" && -n "$addr" ]] || { echo "  core task has no container yet"; return 1; }
  [[ -r "$SSH_KEY" ]] || { echo "  no node ssh key at $SSH_KEY"; return 1; }
  timeout 120 ssh -i "$SSH_KEY" -o BatchMode=yes -o ConnectTimeout=10 \
    -o StrictHostKeyChecking=accept-new \
    -o "UserKnownHostsFile=${FLEETBOT_NODE_KNOWN_HOSTS:-$HERE/../node_known_hosts}" \
    "${FLEETBOT_NODE_SSH_USER:-hlops}@$addr" \
    "docker exec '$cid' /usr/local/bin/hl-entry.sh hl slack-uninstall"
}
uninstall_in_core || echo "  core did not release Slack; the app may stay in the workspace"

if docker service inspect hl-edge_route-db >/dev/null 2>&1; then
  db="$(docker ps -q -f label=com.docker.swarm.service.name=hl-edge_route-db | head -1 || true)"
  [[ -n "$db" ]] || { echo "hl-edge route-db is not running here — refusing to leave $ORG's Slack routes bound" >&2; exit 1; }
  released="$(docker exec "$db" psql -U edge -d edge -v ON_ERROR_STOP=1 -tAc \
    "UPDATE slack_route SET status = 'revoked', updated = now() WHERE instance_base_url = 'https://${ORG}.${DOMAIN}' AND status = 'active' RETURNING team_id")"
  echo "  edge routes revoked: ${released:-none}"
else
  echo "  no hl-edge on this fleet"
fi
