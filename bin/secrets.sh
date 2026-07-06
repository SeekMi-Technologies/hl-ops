#!/usr/bin/env bash
# Materialize docker secrets from SOPS-encrypted files. Idempotent: a docker secret is
# immutable, so "rotate" = remove + recreate (callers must `docker service update` after to
# pick up the new value). Requires: sops (age key in $SOPS_AGE_KEY_FILE), docker on a swarm
# manager. Decrypted plaintext only ever lives in a pipe — never written to disk.
#
#   secrets.sh shared                 # create/rotate the fleet-wide shared secrets
#   secrets.sh org <org>              # create/rotate one org's per-org secrets
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# key=value ... from a decrypted dotenv-style file → docker secret named per arg2 prefix.
_apply() {  # $1 = plaintext file (dotenv)  $2 = name prefix ("" for shared, "<org>_" per org)
  local plain="$1" prefix="$2"
  while IFS='=' read -r key val; do
    [[ -z "$key" || "$key" == \#* ]] && continue
    local name="${prefix}${key,,}"          # e.g. acme_jwt_secret / deepseek_api_key
    docker secret rm "$name" >/dev/null 2>&1 || true
    printf '%s' "$val" | docker secret create "$name" - >/dev/null
    echo "  secret $name"
  done < "$plain"
}

case "${1:-}" in
  shared)
    echo "materializing shared secrets"
    _apply <(sops --decrypt "$HERE/shared/secrets.enc") ""
    ;;
  org)
    org="${2:?usage: secrets.sh org <org>}"
    echo "materializing secrets for $org"
    _apply <(sops --decrypt "$HERE/orgs/$org/secrets.enc") "${org}_"
    ;;
  *) echo "usage: secrets.sh {shared|org <org>}" >&2; exit 2 ;;
esac
