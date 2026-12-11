#!/usr/bin/env bash
# Create <org>_github_edge_register_token for an org with [deploy].github_edge = true.
#
# hl-edge authenticates an org's POST /github/routes/* with
#   HMAC-SHA256(master, "hl-edge/github/register/v1\n<app_id>\n<org>")  (hex)
# where master is the shared github_edge_register_master_key it also mounts (edge/stack.yml).
# Deriving here means a new org needs no edge change. The token is a pure function of the
# master, the App ID and the slug, so an existing secret is kept; after a master rotation,
# `docker secret rm` each org's token (its core must release it first) and redeploy.
#
# The plaintext only lives in a pipe. A no-op for orgs without the flag.
#   github-edge-token.sh <org>
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ORG="${1:?usage: github-edge-token.sh <org>}"
NAME="${ORG}_github_edge_register_token"

# The manager ships Python 3.6 (no tomllib): read the one [deploy] flag by hand.
flag="$(python3 - "$HERE/orgs/$ORG/config.toml" <<'PY'
import re, sys
section = None
for line in open(sys.argv[1], encoding="utf-8"):
    line = line.split("#", 1)[0].strip()
    m = re.fullmatch(r"\[([^\]]+)\]", line)
    if m:
        section = m.group(1).strip()
        continue
    m = re.fullmatch(r"github_edge\s*=\s*(\S+)", line)
    if section == "deploy" and m:
        print(m.group(1))
PY
)"
[[ "$flag" == "true" ]] || exit 0

if docker secret inspect "$NAME" >/dev/null 2>&1; then
  echo "  kept $NAME"
  exit 0
fi
app_id="$(sed -n 's/^HL_GITHUB_APP_ID *= *"\([0-9][0-9]*\)".*/\1/p' "$HERE/base.toml")"
[[ -n "$app_id" ]] || { echo "base.toml has no numeric HL_GITHUB_APP_ID" >&2; exit 2; }

sops --decrypt --input-type dotenv --output-type dotenv "$HERE/shared/secrets.enc" \
  | python3 -c '
import hmac, hashlib, re, sys
org, app_id = sys.argv[1], sys.argv[2]
master = ""
for line in sys.stdin:
    key, _, value = line.rstrip("\n").partition("=")
    if key.lower() == "github_edge_register_master_key":
        master = value
if not re.fullmatch(r"[0-9a-fA-F]{64}", master):
    sys.exit("shared github_edge_register_master_key is missing or not 32 bytes of hex")
message = "hl-edge/github/register/v1\n{}\n{}".format(app_id, org).encode("ascii")
sys.stdout.write(hmac.new(bytes.fromhex(master), message, hashlib.sha256).hexdigest())
' "$ORG" "$app_id" \
  | docker secret create "$NAME" - >/dev/null
echo "  secret $NAME"
