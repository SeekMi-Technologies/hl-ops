#!/usr/bin/env bash
# Is this webui-release run superseded? Prints "superseded=true|false" (for $GITHUB_OUTPUT).
#
# Releases arrive in bursts. The concurrency group keeps one run and one queued run, so the
# dispatches in between are cancelled — and re-running one of those later used to roll the whole
# fleet back to its older image until the next release. A run is superseded when a later
# `webui-release` dispatch exists, whatever that later run's state: the newest dispatch is the
# only one that may roll. Hand-started runs (rollback) are never superseded and never supersede.
set -euo pipefail
: "${GITHUB_REPOSITORY:?}" "${EVENT_NAME:?}" "${RUN_NUMBER:?}"
workflow="${WORKFLOW_FILE:-webui-release.yml}"

if [[ "$EVENT_NAME" != repository_dispatch ]]; then
  echo "superseded=false"
  exit 0
fi

# Runs are listed newest first.
newest="$(gh api "repos/${GITHUB_REPOSITORY}/actions/workflows/${workflow}/runs?event=repository_dispatch&per_page=1" \
  --jq '.workflow_runs[0] | "\(.run_number) \(.html_url)"')"
read -r newest_number newest_url <<< "$newest"
[[ "$newest_number" =~ ^[0-9]+$ ]] || { echo "could not read the newest ${workflow} run: '$newest'" >&2; exit 1; }

if (( newest_number > RUN_NUMBER )); then
  echo "::notice::Run #${RUN_NUMBER} is superseded by run #${newest_number} (${newest_url}); not pinning or rolling. To roll this image anyway, start the workflow by hand with it." >&2
  echo "superseded=true"
else
  echo "superseded=false"
fi
