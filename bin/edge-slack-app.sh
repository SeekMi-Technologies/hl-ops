#!/usr/bin/env bash
# Add (or re-key) one extra Slack app on hl-edge: `edge-slack-app.sh <APP_ID>` with the app's
# signing secret on stdin. Runs on the fleet manager (edge-slack-app.yml drives it).
#
# hl-edge reads its extra apps from the docker secret hl-edge_slack_extra_apps
# ("APP_ID:SIGNING_SECRET[,…]", edge/stack.yml). Docker secrets are immutable and cannot be
# removed while mounted, so the edge moves onto a temporary copy, the real secret is recreated,
# and the edge moves back: two restarts of the edge, and the service ends exactly as
# edge/stack.yml declares it. The copy of the latest run is kept so a rollback of the service
# still finds its secret. A run that died half-way is finished by running it again.
# No secret value is ever printed.
set -euo pipefail

APP="${1:?usage: edge-slack-app.sh <APP_ID> < signing-secret}"
OVERWRITE="${OVERWRITE:-false}"
SERVICE=hl-edge_edge
SECRET=hl-edge_slack_extra_apps

[[ "$APP" =~ ^A[A-Z0-9]{8,14}$ ]] || { echo "not a Slack app id: $APP" >&2; exit 2; }
signing="$(tr -d '[:space:]')"
[[ "$signing" =~ ^[0-9a-f]{32}$ ]] || { echo "the signing secret must be 32 hex characters" >&2; exit 2; }

docker service inspect "$SERVICE" >/dev/null 2>&1 || { echo "$SERVICE is not deployed here" >&2; exit 1; }
official="$(docker service inspect "$SERVICE" \
  --format '{{range .Spec.TaskTemplate.ContainerSpec.Env}}{{println .}}{{end}}' \
  | sed -n 's/^HLEDGE_SLACK_APP_ID=//p' | head -1)"
[[ "$APP" != "$official" ]] || { echo "$APP is the official app; its secret is hl-edge_slack_signing_secret" >&2; exit 2; }

ctr="$(docker ps -q -f "label=com.docker.swarm.service.name=$SERVICE" | head -1 || true)"
[[ -n "$ctr" ]] || { echo "$SERVICE has no running container; refusing to guess the current app list" >&2; exit 1; }
current="$(docker exec "$ctr" cat "/run/secrets/$SECRET")"

next="$(CURRENT="$current" APP="$APP" SIGNING="$signing" OVERWRITE="$OVERWRITE" python3 - <<'PY'
import os
import sys

app, signing = os.environ["APP"], os.environ["SIGNING"]
pairs, seen = [], False
for item in os.environ["CURRENT"].split(","):
    app_id, _, secret = item.strip().partition(":")
    if not app_id or not secret:
        continue
    if app_id == app:
        seen = True
        if secret != signing and os.environ["OVERWRITE"] != "true":
            sys.exit(f"{app} is already on the edge with a different signing secret; pass overwrite to replace it")
        secret = signing
    pairs.append(f"{app_id}:{secret}")
if not seen:
    pairs.append(f"{app}:{signing}")
print(",".join(pairs), end="")
PY
)"

mounted="$(docker service inspect "$SERVICE" \
  --format '{{range .Spec.TaskTemplate.ContainerSpec.Secrets}}{{println .SecretName}}{{end}}')"
temp="$(grep -E "^${SECRET}_[0-9]+\$" <<< "$mounted" | head -1 || true)"
if [[ -z "$temp" ]]; then
  if [[ "$next" == "$current" ]]; then
    echo "$APP is already configured on the edge."
    exit 0
  fi
  temp="${SECRET}_$(date +%s%N)"
  printf %s "$next" | docker secret create "$temp" - >/dev/null
  docker service update --detach=false --quiet \
    --secret-rm "$SECRET" --secret-add "source=$temp,target=$SECRET" "$SERVICE" >/dev/null
fi
docker secret rm "$SECRET" >/dev/null 2>&1 || true
printf %s "$next" | docker secret create "$SECRET" - >/dev/null
docker service update --detach=false --quiet \
  --secret-rm "$temp" --secret-add "source=$SECRET,target=$SECRET" "$SERVICE" >/dev/null
# $temp stays: the service's previous spec (what `docker service rollback` restores) mounts it,
# and it holds the same list. Copies left by earlier runs are no longer referenced.
docker secret ls --format '{{.Name}}' | grep -E "^${SECRET}_[0-9]+\$" | grep -vx "$temp" \
  | xargs -r docker secret rm >/dev/null 2>&1 || true
echo "$APP is configured on the edge."
