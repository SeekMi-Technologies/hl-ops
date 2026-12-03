# Sourced by bin/webui-rollout.sh (fleet) and bin/webui-org-rollout.sh (one org): the webui
# sidecar's image swap. Only ever touches ${org}_webui; core is not rendered or restarted.

# First `key = "value"` in a toml file, by sed: the box's python predates tomllib.
_toml_str() { sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*\"\([^\"]*\)\".*/\1/p" "$2" 2>/dev/null | head -1; }

LOCK="${HL_FLEET_LOCK_DIR:-/opt/hl-fleet}/.fleet-op.lock"

# locked <wait> <cmd>... — run cmd holding the fleet lock. 75 = lock busy, nothing ran.
# Children see HL_FLEET_LOCK_HELD, so deploy.sh does not try to take it again.
locked() {
  local wait="$1" rc=0; shift
  if ! ( : >>"$LOCK" ) 2>/dev/null; then
    "$@" || rc=$?   # cannot open the lock: run unlocked, as _flock.sh does (and deploy.sh warns)
    return $(( rc ? 1 : 0 ))
  fi
  exec 201>>"$LOCK"
  if ! flock --wait "$wait" 201; then
    exec 201>&-
    echo "fleet lock busy for ${wait}s — deferring" >&2
    return 75
  fi
  HL_FLEET_LOCK_HELD=1 "$@" || rc=$?
  exec 201>&-
  return $(( rc ? 1 : 0 ))
}

# webui_state <org> — "spec-image|update-state" of the org's webui service.
webui_state() {
  docker service inspect "${1}_webui" --format \
    '{{.Spec.TaskTemplate.ContainerSpec.Image}}|{{if .UpdateStatus}}{{.UpdateStatus.State}}{{end}}' \
    2>/dev/null || true
}

on_image() { [[ "$1" == "$2" || "$1" == "$2@"* ]]; }

smoke() {
  local url="https://${1}.${2}/__webui/health" i
  echo "smoke: $url"
  for (( i = 0; i < ${HL_WEBUI_SMOKE_TRIES:-24}; i++ )); do
    curl -fsS --max-time 5 "$url" >/dev/null 2>&1 && { echo "healthy"; return 0; }
    sleep 5
  done
  echo "FAILED: $url never returned 200" >&2
  return 1
}

# fast_path <org> <image> <domain> — make the webui service run <image>, healthy. Re-checks the
# state under the lock: a concurrent op may have changed it since the loop looked.
fast_path() {
  local org="$1" image="$2" domain="$3" spec state force=()
  IFS='|' read -r spec state < <(webui_state "$org") || true
  if ! on_image "$spec" "$image" || [[ "$state" == paused || "$state" == rollback_* ]]; then
    # Same image but a paused/rolled-back update: re-applying the spec is a no-op, so force.
    on_image "$spec" "$image" && force=(--force)
    docker service update --with-registry-auth --detach=false --quiet "${force[@]}" \
      --image "$image" "${org}_webui" >/dev/null || true
    IFS='|' read -r spec state < <(webui_state "$org") || true
  fi
  if ! on_image "$spec" "$image" || [[ "$state" == paused || "$state" == rollback_* ]]; then
    echo "FAILED: ${org}_webui is on ${spec:-<none>} (update ${state:-unknown}), not $image" >&2
    docker service ps "${org}_webui" --no-trunc --format '  {{.Image}} {{.CurrentState}} {{.Error}}' \
      2>/dev/null | head -5 >&2 || true
    return 1
  fi
  smoke "$org" "$domain"
}
