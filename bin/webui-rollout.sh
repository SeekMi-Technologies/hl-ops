#!/usr/bin/env bash
# Roll the fleet onto base.toml's current [fleet].webui_image — the fan-out half of
# .github/workflows/webui-release.yml, run on the swarm manager after that workflow has
# committed the new tag.
#
# Three kinds of org, three costs:
#
#   1. Already runs the sidecar (${org}_webui exists) — the FAST PATH. Only the webui image
#      changed, so only the webui service is updated: `docker service update --image`, swarm's
#      30 s monitor, then /__webui/health. Core is not re-rendered and not restarted. This used
#      to be a full bin/deploy.sh per org, which also re-rendered core — so every webui release
#      quietly shipped whatever base.toml / hl-entry.sh drift had piled up since that org's last
#      deploy, restarted every core, and paid core's 240 s monitor each time (~85 min a release).
#      Fleet config reaches cores through deploy.yml / bin/deploy.sh, not through a webui release.
#      No fleet lock: it touches nothing but this org's webui service.
#
#   2. No sidecar yet and its core cannot serve one (defaulted webui, /api/login-options not 200)
#      — skipped without touching anything. deploy.sh would render it without a webui anyway.
#
#   3. No sidecar yet but eligible (core answers 200, or the org sets [deploy].webui = true) —
#      the FULL PATH: bin/deploy.sh at the org's CURRENT core image, because turning the sidecar
#      on also moves the host's catch-all router off core. Takes the fleet lock per org with a
#      short wait; an org whose lock is busy is deferred and retried once at the end (with
#      deploy.sh's normal wait) instead of failing the whole release.
#
# Canary order: sandbox, then acme, then everyone else alphabetically. The first failing org
# stops the rollout (swarm's start-first rollback has already restored that org's sidecar);
# orgs after it stay on the previous webui until the next release or a manual re-run.
#
#   webui-rollout.sh                 # every provisioned org
#   webui-rollout.sh sandbox acme    # just these
#
# Tunables: HL_ROLLOUT_LOCK_WAIT (default 120 s, full path only), HL_WEBUI_SMOKE_TRIES (24, 5 s apart).
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$HERE"

if (( $# )); then
  orgs=("$@")
else
  mapfile -t rest < <(find orgs -mindepth 1 -maxdepth 1 -type d -printf '%f\n' \
                        | grep -vxE 'sandbox|acme' | sort)
  orgs=()
  for o in sandbox acme "${rest[@]}"; do [[ -d "orgs/$o" ]] && orgs+=("$o"); done
fi

# First `key = "value"` in a toml file, by sed: the box's python predates tomllib.
_toml_str() { sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*\"\([^\"]*\)\".*/\1/p" "$2" 2>/dev/null | head -1; }

LOCK="${HL_FLEET_LOCK_DIR:-/opt/hl-fleet}/.fleet-op.lock"

# fast_path <org> <image> <domain> — update the webui service in place; 0 = updated and healthy.
fast_path() {
  local org="$1" image="$2" domain="$3" spec state url i
  docker service update --with-registry-auth --detach=false --quiet --image "$image" \
    "${org}_webui" >/dev/null || true
  IFS='|' read -r spec state < <(docker service inspect "${org}_webui" --format \
    '{{.Spec.TaskTemplate.ContainerSpec.Image}}|{{if .UpdateStatus}}{{.UpdateStatus.State}}{{end}}') || true
  if [[ "$spec" != "$image" && "$spec" != "$image@"* ]] || [[ "$state" == rollback_* || "$state" == paused ]]; then
    echo "FAILED: ${org}_webui is on ${spec:-<none>} (update ${state:-unknown}), not $image" >&2
    docker service ps "${org}_webui" --no-trunc --format '  {{.Image}} {{.CurrentState}} {{.Error}}' \
      2>/dev/null | head -5 >&2 || true
    return 1
  fi
  url="https://${org}.${domain}/__webui/health"
  echo "smoke: $url"
  for (( i = 0; i < ${HL_WEBUI_SMOKE_TRIES:-24}; i++ )); do
    curl -fsS --max-time 5 "$url" >/dev/null 2>&1 && { echo "healthy"; return 0; }
    sleep 5
  done
  echo "FAILED: $url never returned 200" >&2
  return 1
}

# full_path <org> <core-image> [wait] — bin/deploy.sh under the fleet lock taken HERE with a
# short wait. 0 = deployed, 1 = failed, 75 = lock busy (deferred).
full_path() {
  local org="$1" core="$2" wait="${3:-${HL_ROLLOUT_LOCK_WAIT:-120}}" rc=0
  if ! ( : >>"$LOCK" ) 2>/dev/null; then
    "$HERE/bin/deploy.sh" "$org" "$core" || rc=$?   # deploy.sh warns and runs unlocked
    return $(( rc ? 1 : 0 ))
  fi
  exec 201>>"$LOCK"
  if ! flock --wait "$wait" 201; then
    exec 201>&-
    echo "fleet lock busy for ${wait}s — deferring $org"
    return 75
  fi
  HL_FLEET_LOCK_HELD=1 "$HERE/bin/deploy.sh" "$org" "$core" || rc=$?
  exec 201>&-
  return $(( rc ? 1 : 0 ))
}

fleet_image="$(_toml_str webui_image base.toml)"
fleet_domain="$(_toml_str domain base.toml)"
updated=() current=() enabled=() skipped=() deferred=() failed=""

for org in "${orgs[@]}"; do
  cfg="orgs/$org/config.toml"
  # An explicit opt-out never needs a webui roll.
  if grep -qE '^[[:space:]]*webui[[:space:]]*=[[:space:]]*false' "$cfg" 2>/dev/null; then
    skipped+=("$org(opted-out)"); continue
  fi
  core="$(docker service inspect --format '{{ (index .Spec.TaskTemplate.ContainerSpec.Image) }}' \
            "${org}_core" 2>/dev/null || true)"
  if [[ -z "$core" ]]; then
    skipped+=("$org(not-provisioned)"); continue
  fi
  image="$(_toml_str webui_image "$cfg")"; image="${image:-$fleet_image}"
  domain="$(_toml_str domain "$cfg")"; domain="${domain:-$fleet_domain}"

  have="$(docker service inspect --format '{{.Spec.TaskTemplate.ContainerSpec.Image}}' \
            "${org}_webui" 2>/dev/null || true)"
  if [[ -n "$have" ]]; then
    if [[ "$have" == "$image" || "$have" == "$image@"* ]]; then
      current+=("$org"); continue
    fi
    echo "::group::webui rollout (fast): $org → $image"
    if fast_path "$org" "$image" "$domain"; then
      echo "::endgroup::"; updated+=("$org"); continue
    fi
    echo "::endgroup::"; failed="$org"; break
  fi

  # No sidecar yet. A defaulted webui needs a core that serves the console's API; an org's own
  # [deploy].webui = true is never gated (same rule as deploy.sh / render.py).
  if ! grep -qE '^[[:space:]]*webui[[:space:]]*=[[:space:]]*true' "$cfg" 2>/dev/null \
      && [[ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 \
               "https://${org}.${domain}/api/login-options" 2>/dev/null)" != "200" ]]; then
    skipped+=("$org(core-too-old)"); continue
  fi
  echo "::group::webui rollout (enable): $org @ $core"
  rc=0; full_path "$org" "$core" || rc=$?
  echo "::endgroup::"
  case "$rc" in
    0)  if docker service inspect "${org}_webui" >/dev/null 2>&1; then enabled+=("$org")
        else skipped+=("$org(core-too-old)"); fi ;;
    75) deferred+=("$org:$core") ;;
    *)  failed="$org"; break ;;
  esac
done

# Orgs whose lock was busy: one more try each, with deploy.sh's full wait.
still=()
if [[ -z "$failed" ]]; then
  for entry in "${deferred[@]}"; do
    org="${entry%%:*}" core="${entry#*:}"
    echo "::group::webui rollout (enable, retry): $org @ $core"
    rc=0; full_path "$org" "$core" "${HL_FLEET_LOCK_WAIT:-900}" || rc=$?
    echo "::endgroup::"
    case "$rc" in
      0)  enabled+=("$org") ;;
      75) still+=("$org") ;;
      *)  failed="$org"; break ;;
    esac
  done
fi

echo "webui rollout summary"
echo "  updated:  ${updated[*]:-none}"
echo "  enabled:  ${enabled[*]:-none}"
echo "  current:  ${current[*]:-none}"
echo "  skipped:  ${skipped[*]:-none}"
if (( ${#still[@]} )); then
  echo "  DEFERRED: ${still[*]} — fleet lock stayed busy; re-run for these orgs" >&2
fi
if [[ -n "$failed" ]]; then
  echo "  FAILED:   $failed — rollout stopped; later orgs were not touched" >&2
  exit 1
fi
(( ${#still[@]} == 0 ))
