#!/usr/bin/env bash
# Sourced helper: make sure ONE org has its artifact blob store (bin/blobstore.py ensure —
# bucket hl-<org>, its own Contabo user, the isolation policy, <org>_blob_* docker secrets).
#
# Not a script — `source` it. provision.sh and deploy.sh both call it, because an org
# provisioned before the blob store existed only ever passes through deploy.sh again: with
# the ensure living in provision.sh alone, `upgrade all` rolled every existing org onto an
# image with save_artifact and none of them got a bucket to save into.
#
#   hl_blob_ensure <org>
#
# Once per org: when the org's keys already exist as docker secrets it returns at once,
# without a Contabo call, so the routine deploy neither waits on nor depends on Contabo.
#
# Two callers, two places the Contabo credentials can be:
#   fleet bot   CONTABO_* in the environment (bot/config.py forwards them) and a python
#               with boto3 — run blobstore.py right here.
#   CD          hl-ops' deploy workflow runs this over SSH on the manager HOST: python 3.6,
#               no boto3, no credentials. The fleet bot's container on the same node has
#               all three (the credentials as its fleetbot_contabo_env secret), so run it
#               there. The account-wide credentials stay in ONE place and never land on
#               the host's disk or in GitHub.
#
# FAIL-CLOSED: anything that stops the ensure returns non-zero, and both callers stop
# before they migrate or roll — an upgraded org without its bucket is an error, not a
# warning. (A Contabo or fleet-bot outage therefore blocks deploys of an org that has no
# bucket YET; once its keys exist the fast path above never looks again.)

HL_FLEETBOT_SERVICE="${HL_FLEETBOT_SERVICE:-fleetbot_bot}"

hl_slack_onboarding_without_artifacts() {
  [[ "$1" == slackonboardtest ]] || return 1
  awk '
    /^[[:space:]]*\[/ { deploy = ($0 ~ /^[[:space:]]*\[deploy\][[:space:]]*(#.*)?$/) }
    deploy && /^[[:space:]]*artifact_store[[:space:]]*=[[:space:]]*"disabled"[[:space:]]*(#.*)?$/ { disabled = 1 }
    END { exit !disabled }
  ' "$2"
}

hl_blob_ensure() {
  local org="$1" here bot
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  if hl_slack_onboarding_without_artifacts "$org" "$here/orgs/$org/config.toml"; then
    if docker secret inspect "${org}_blob_access_key" >/dev/null 2>&1 \
      || docker secret inspect "${org}_blob_secret_key" >/dev/null 2>&1; then
      echo "FAILED: $org has artifact credentials; resolve them before disabling its store" >&2
      return 1
    fi
    echo "artifact store disabled for Slack onboarding org $org"
    return 0
  fi
  if docker secret inspect "${org}_blob_access_key" >/dev/null 2>&1; then
    return 0
  fi
  # Checked in bash, not by blobstore.py `configured`: on the host, python3 is 3.6 and
  # cannot even parse the script.
  if [[ -n "${CONTABO_CLIENT_ID:-}" ]]; then
    python3 "$here/bin/blobstore.py" ensure "$org" && return 0
    echo "FAILED: blob store for $org (Contabo) — see above" >&2
    return 1
  fi
  bot="$(docker ps -q -f "label=com.docker.swarm.service.name=${HL_FLEETBOT_SERVICE}" \
         | head -1)"
  if [[ -z "$bot" ]]; then
    echo "FAILED: blob store for $org — no CONTABO_* here and no ${HL_FLEETBOT_SERVICE}" \
         "container on this node to run it in" >&2
    return 1
  fi
  # THIS checkout's blobstore.py, copied in — not the bot's own checkout, which only
  # moves when the bot next runs an op and so can be older than the deploy calling it.
  docker cp "$here/bin/blobstore.py" "$bot:/tmp/hl-blobstore.py" >/dev/null \
    && docker exec -e CONTABO_ENV_FILE=/run/secrets/fleetbot_contabo_env \
         "$bot" python3 /tmp/hl-blobstore.py ensure "$org" && return 0
  echo "FAILED: blob store for $org (via the fleet bot) — see above" >&2
  return 1
}
