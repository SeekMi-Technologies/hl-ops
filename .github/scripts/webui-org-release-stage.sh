#!/usr/bin/env bash
# webui-org-release.yml's manager session: copy the rollout script and ONE org's config into a
# per-run directory on the manager and run a command there. Not ~/hl-ops: that checkout is
# shared with every other release, and a full sync from an older snapshot would overwrite files
# a concurrent release is reading.
#
#   webui-org-release-stage.sh '<command>'    # stage (again), then run it in the staging copy;
#                                             # this script's stdin is passed to <command>
#   webui-org-release-stage.sh --clean        # remove the staging copy
#
# Env: SSH_USER, SSH_HOST, RUNNER_TEMP/key, GITHUB_RUN_ID, GITHUB_RUN_ATTEMPT; ORG to stage.
set -euo pipefail
ssh_opts=(-i "$RUNNER_TEMP/key" -o ServerAliveInterval=30 -o ServerAliveCountMax=10 -o StrictHostKeyChecking=accept-new)
stage="hl-webui-org-release/${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
dest="$SSH_USER@$SSH_HOST"

if [[ "${1:-}" == --clean ]]; then
  ssh "${ssh_opts[@]}" "$dest" "rm -rf '$stage'"
  exit 0
fi
# Staging must not read stdin: it belongs to the command (e.g. docker login --password-stdin).
ssh "${ssh_opts[@]}" "$dest" "mkdir -p '$stage'" </dev/null
rsync -azR -e "ssh ${ssh_opts[*]}" \
  bin/_webui.sh bin/webui-org-rollout.sh base.toml "orgs/$ORG/config.toml" "$dest:$stage/" </dev/null
ssh "${ssh_opts[@]}" "$dest" "cd '$stage' && $1"
