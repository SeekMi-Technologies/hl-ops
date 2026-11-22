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
#      An org whose spec already names the image is NOT taken on trust: a re-run after a failed
#      canary would otherwise wave it through. Its update must have completed and its health
#      must answer (else the rollout stops there); a paused/rolled-back update is forced again.
#
#   2. No sidecar yet and its core cannot serve one (defaulted webui, /api/login-options not 200)
#      — skipped without touching anything. deploy.sh would render it without a webui anyway.
#
#   3. No sidecar yet but eligible (core answers 200, or the org sets [deploy].webui = true) —
#      the FULL PATH: bin/deploy.sh at the org's CURRENT core image, because turning the sidecar
#      on also moves the host's catch-all router off core.
#
# Both writing paths hold the fleet lock (bin/_flock.sh): a core deploy that
# rendered this org's stack before the new pin would otherwise re-apply the old webui image
# right after we set the new one. The wait is short (HL_ROLLOUT_LOCK_WAIT); an org whose lock is
# busy is deferred and retried once at the end with deploy.sh's normal wait, instead of one long
# CD deploy failing the whole release.
#
# Canary order: sandbox, then acme, serially; remaining fast writes share one locked batch,
# then full paths/skips run serially. On failure, drain in-flight work without starting more.
#
#   webui-rollout.sh                 # every provisioned org
#   webui-rollout.sh sandbox acme    # just these
#
# Tunables: HL_ROLLOUT_PARALLEL (4; 1 keeps serial order), HL_ROLLOUT_LOCK_WAIT (120 s),
# HL_FLEET_LOCK_WAIT (900 s retry), HL_WEBUI_SMOKE_TRIES (24, 5 s apart).
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$HERE"
parallel="${HL_ROLLOUT_PARALLEL:-4}"
if [[ ! "$parallel" =~ ^[1-9][0-9]*$ ]]; then
  echo "HL_ROLLOUT_PARALLEL must be a positive integer" >&2
  exit 1
fi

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

fleet_image="$(_toml_str webui_image base.toml)"
fleet_domain="$(_toml_str domain base.toml)"
updated=() current=() enabled=() skipped=() deferred=() still=() failed=""

# record <kind> <org> <rc> — file one attempt's outcome. 1 = stop the rollout.
record() {
  local kind="$1" org="$2" rc="$3"
  case "$rc" in
    0)  if [[ "$kind" == fast ]]; then updated+=("$org")
        # deploy.sh renders without the sidecar if the core gate failed by the time it ran.
        elif docker service inspect "${org}_webui" >/dev/null 2>&1; then enabled+=("$org")
        else skipped+=("$org(core-too-old)"); fi ;;
    75) return 75 ;;
    *)  failed="${failed:+$failed }$org"; return 1 ;;
  esac
}

# attempt <kind> <org> <arg> <domain> <wait> — one locked try of the fast or full path.
attempt() {
  local kind="$1" org="$2" arg="$3" domain="$4" wait="$5" rc=0
  echo "::group::webui rollout ($kind): $org → $arg"
  if [[ "$kind" == fast ]]; then
    locked "$wait" fast_path "$org" "$arg" "$domain" || rc=$?
  else
    locked "$wait" "$HERE/bin/deploy.sh" "$org" "$arg" || rc=$?
  fi
  echo "::endgroup::"
  record "$kind" "$org" "$rc"
}

roll_org() {
  local org="$1" cfg core image domain have state rc
  cfg="orgs/$org/config.toml"
  # An explicit opt-out never needs a webui roll.
  if grep -qE '^[[:space:]]*webui[[:space:]]*=[[:space:]]*false' "$cfg" 2>/dev/null; then
    skipped+=("$org(opted-out)"); return 0
  fi
  core="$(docker service inspect --format '{{ (index .Spec.TaskTemplate.ContainerSpec.Image) }}' \
            "${org}_core" 2>/dev/null || true)"
  if [[ -z "$core" ]]; then
    skipped+=("$org(not-provisioned)"); return 0
  fi
  image="$(_toml_str webui_image "$cfg")"; image="${image:-$fleet_image}"
  domain="$(_toml_str domain "$cfg")"; domain="${domain:-$fleet_domain}"

  IFS='|' read -r have state < <(webui_state "$org") || true
  if [[ -n "$have" ]]; then
    # Already on the image with a finished update: no write, so no lock — but it must be healthy
    # before the rollout moves past it (a failed canary must not pass on a re-run).
    if on_image "$have" "$image" && [[ "$state" != paused && "$state" != rollback_* ]]; then
      if smoke "$org" "$domain" >/dev/null; then current+=("$org"); return 0; fi
      echo "FAILED: $org is on $image but unhealthy" >&2
      failed="$org"; return 1
    fi
    rc=0; attempt fast "$org" "$image" "$domain" "${HL_ROLLOUT_LOCK_WAIT:-120}" || rc=$?
    (( rc == 75 )) && { deferred+=("fast|$org|$image|$domain"); return 0; }
    return "$rc"
  fi

  # No sidecar yet. A defaulted webui needs a core that serves the console's API; an org's own
  # [deploy].webui = true is never gated (same rule as deploy.sh / render.py).
  if ! grep -qE '^[[:space:]]*webui[[:space:]]*=[[:space:]]*true' "$cfg" 2>/dev/null \
      && [[ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 \
               "https://${org}.${domain}/api/login-options" 2>/dev/null)" != "200" ]]; then
    skipped+=("$org(core-too-old)"); return 0
  fi
  rc=0; attempt full "$org" "$core" "$domain" "${HL_ROLLOUT_LOCK_WAIT:-120}" || rc=$?
  (( rc == 75 )) && { deferred+=("full|$org|$core|$domain"); return 0; }
  return "$rc"
}

# Parent owns fd 201 throughout; workers close their copy before invoking any children.
batch() {
  local dir next=0 active=0 interrupted=0 i org image domain rc
  local -a pids=()
  dir="$(mktemp -d)"
  trap "rm -rf $(printf '%q' "$dir")" EXIT
  trap 'interrupted=129' HUP
  trap 'interrupted=130' INT
  trap 'interrupted=143' TERM
  trap "rm -rf $(printf '%q' "$dir"); trap - EXIT RETURN HUP INT TERM" RETURN
  while (( next < ${#batch_orgs[@]} || active )); do
    for i in "${!pids[@]}"; do
      kill -0 "${pids[$i]}" 2>/dev/null && continue
      wait "${pids[$i]}" || true
      cat "$dir/$i.log"
      rc=1
      [[ ! -s "$dir/$i.rc" ]] || rc="$(<"$dir/$i.rc")"
      if [[ "$rc" == cancelled ]]; then
        echo "CANCELLED: ${batch_orgs[$i]} — rollout interrupted"
      else
        record fast "${batch_orgs[$i]}" "$rc" || true
      fi
      unset 'pids[i]'
      active=$((active - 1))
    done
    while [[ -z "$failed" ]] && (( !interrupted && active < parallel && next < ${#batch_orgs[@]} )); do
      i=$next org="${batch_orgs[$next]}" image="${batch_images[$next]}" domain="${batch_domains[$next]}"
      (
        trap - EXIT RETURN HUP INT TERM
        exec 201>&-
        rc=0
        echo "::group::webui rollout (fast): $org → $image"
        if (( interrupted )); then
          rc=cancelled
        else
          HL_FLEET_LOCK_HELD=1 fast_path "$org" "$image" "$domain" || rc=$?
        fi
        echo "::endgroup::"
        echo "$rc" > "$dir/$i.rc"
      ) > "$dir/$i.log" 2>&1 &
      pids[$i]=$!
      next=$((next + 1)) active=$((active + 1))
    done
    (( active )) || break
    wait -n || true
  done
  (( interrupted == 0 )) || exit "$interrupted"
  [[ -z "$failed" ]]
}

if (( parallel == 1 )); then
  for org in "${orgs[@]}"; do roll_org "$org" || break; done
else
  batch_orgs=() batch_images=() batch_domains=() serial=()
  for org in sandbox acme; do
    for selected in "${orgs[@]}"; do
      [[ "$org" == "$selected" ]] || continue
      roll_org "$org" || break 2
    done
  done
  if [[ -z "$failed" ]]; then
    for org in "${orgs[@]}"; do
      [[ "$org" != sandbox && "$org" != acme ]] || continue
      cfg="orgs/$org/config.toml"
      if [[ ! -f "$cfg" ]] || grep -qE '^[[:space:]]*webui[[:space:]]*=[[:space:]]*false' "$cfg" \
          || ! docker service inspect "${org}_core" >/dev/null 2>&1; then
        serial+=("$org")
        continue
      fi
      IFS='|' read -r have state < <(webui_state "$org") || true
      image="$(_toml_str webui_image "$cfg")"; image="${image:-$fleet_image}"
      if [[ -n "$have" ]] && on_image "$have" "$image" \
          && [[ "$state" != paused && "$state" != rollback_* ]]; then
        roll_org "$org" || break
      elif [[ -n "$have" ]]; then
        domain="$(_toml_str domain "$cfg")"; domain="${domain:-$fleet_domain}"
        batch_orgs+=("$org") batch_images+=("$image") batch_domains+=("$domain")
      else
        serial+=("$org")
      fi
    done
    if [[ -z "$failed" ]] && (( ${#batch_orgs[@]} )); then
      rc=0; locked "${HL_ROLLOUT_LOCK_WAIT:-120}" batch || rc=$?
      if (( rc == 75 )); then
        for i in "${!batch_orgs[@]}"; do
          deferred+=("fast|${batch_orgs[$i]}|${batch_images[$i]}|${batch_domains[$i]}")
        done
      fi
    fi
    if [[ -z "$failed" ]]; then
      for org in "${serial[@]}"; do roll_org "$org" || break; done
    fi
  fi
fi

# Orgs whose lock was busy: one more try each, with deploy.sh's full wait.
if [[ -z "$failed" ]]; then
  for entry in "${deferred[@]}"; do
    IFS='|' read -r kind org arg domain <<<"$entry"
    rc=0; attempt "$kind" "$org" "$arg" "$domain" "${HL_FLEET_LOCK_WAIT:-900}" || rc=$?
    (( rc == 75 )) && { still+=("$org"); continue; }
    (( rc == 0 )) || break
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
