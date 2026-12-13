#!/usr/bin/env bash
# Materialize docker secrets from SOPS-encrypted files. Idempotent: a docker secret is
# immutable, so "rotate" = remove + recreate (callers must `docker service update` after to
# pick up the new value). Requires: sops (age key in $SOPS_AGE_KEY_FILE), docker on a swarm
# manager. Decrypted plaintext only ever lives in a pipe — never written to disk.
#
#   secrets.sh shared                 # create/rotate the fleet-wide shared secrets
#   secrets.sh shared-live [<name>]   # create the shared Live secret (default realtime_api_key) only if absent
#   secrets.sh org <org>              # create/rotate one org's per-org secrets
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# The .enc files carry no extension sops recognizes, so it can't guess the store and defaults to
# JSON — choking on the leading `#` comment ("invalid character '#'"). Pin dotenv both ways.
SOPS_DEC="sops --decrypt --input-type dotenv --output-type dotenv"

# key=value ... from a decrypted dotenv-style file → docker secret named per arg2 prefix.
_apply() {  # $1 = plaintext file (dotenv)  $2 = name prefix ("" for shared, "<org>_" per org)
  local plain="$1" prefix="$2"
  local line key val
  # Splitting with read's IFS drops a single trailing '=' (base64 padding).
  # Read the complete line, then split only at its first equals sign.
  while IFS= read -r line || [[ -n "$line" ]]; do
    [[ "$line" == *=* ]] || continue
    key="${line%%=*}"
    val="${line#*=}"
    [[ -z "$key" || "$key" == \#* ]] && continue
    # macOS operator machines still ship Bash 3.2, which has no `${key,,}` case
    # expansion. Keep this hot path portable across operator macOS and manager Linux.
    local lower_key
    lower_key="$(printf '%s' "$key" | tr '[:upper:]' '[:lower:]')"
    local name="${prefix}${lower_key}"      # e.g. acme_jwt_secret / deepseek_api_key
    # Shared Live always uses the create-only helper, including during provision.
    [[ "$name" == realtime_api_key ]] && continue
    # Skip blanks: docker rejects a 0-byte secret, and optional platform keys (langfuse,
    # composio_webhook) are legitimately empty. render.py only wires secrets that exist, so a
    # skipped one is simply absent → the app falls back to its "" default (feature off).
    [[ -z "$val" ]] && { echo "  skip $name (empty — optional/unset)"; continue; }
    if [[ "$lower_key" == realtime_api_key ]]; then
      echo "  kept legacy $name (not selected for Live)"
      continue
    fi
    # Idempotent + safe when onboarding another org: a docker secret is immutable, so "rotate" =
    # rm + recreate — but swarm refuses to rm a secret a running service mounts. So: if it exists,
    # try to remove; if that fails (in use), keep the existing value. A genuine rotation of an
    # in-use shared secret needs the service to release it first (scale down / redeploy).
    if docker secret inspect "$name" >/dev/null 2>&1; then
      if docker secret rm "$name" >/dev/null 2>&1; then
        printf '%s' "$val" | docker secret create "$name" - >/dev/null
        echo "  rotated $name"
      else
        echo "  kept $name (in use — unchanged)"
      fi
    else
      printf '%s' "$val" | docker secret create "$name" - >/dev/null
      echo "  secret $name"
    fi
  done < "$plain"
}

case "${1:-}" in
  shared)
    echo "materializing shared secrets"
    _apply <($SOPS_DEC "$HERE/shared/secrets.enc") ""
    python3 "$HERE/bin/ensure-shared-live-secret.py"
    ;;
  shared-live)
    python3 "$HERE/bin/ensure-shared-live-secret.py" ${2:+"$2"}
    ;;
  org)
    org="${2:?usage: secrets.sh org <org>}"
    echo "materializing secrets for $org"
    _apply <($SOPS_DEC "$HERE/orgs/$org/secrets.enc") "${org}_"
    ;;
  bot)
    # The fleet bot's own secrets (bot/secrets.enc keys are already fleetbot_-prefixed).
    echo "materializing fleet-bot secrets"
    _apply <($SOPS_DEC "$HERE/bot/secrets.enc") ""
    ;;
  *) echo "usage: secrets.sh {shared|shared-live [<name>]|org <org>|bot}" >&2; exit 2 ;;
esac
