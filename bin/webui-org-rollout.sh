#!/usr/bin/env bash
# Put ONE org's webui sidecar on one image — the manager half of
# .github/workflows/webui-org-release.yml (a push to stevin-webui's org/<org> branch).
#
# Stricter than bin/webui-rollout.sh on purpose. That script may skip an org, fall back to the
# fleet image, or run a full bin/deploy.sh to turn a sidecar on. An org release does none of
# those: the org must be configured, not opted out, provisioned, and already running its
# sidecar, or nothing is changed and the run fails. Core is never rendered, deployed or
# migrated here; only `docker service update --image` on ${org}_webui, then /__webui/health.
# A swap that lands but fails that health check is undone: the previous image is put back.
#
# Runs from a per-run staging copy (this script, _webui.sh, base.toml and the org's config),
# not from ~/hl-ops, so overlapping releases never read each other's files. After a healthy swap
# it writes the one pin into ~/hl-ops ($HL_OPS_CHECKOUT) so a manual deploy from there keeps it.
#
#   webui-org-rollout.sh --check <org>      # preflight only; changes nothing
#   webui-org-rollout.sh <org> <image>      # image must be orgs/<org>/config.toml's pin
#
# Tunables: HL_FLEET_LOCK_WAIT (900 s), HL_WEBUI_SMOKE_TRIES (24, 5 s apart).
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$HERE"
source "$HERE/bin/_webui.sh"

die() { echo "NOT DEPLOYED: $*" >&2; exit 1; }

check_only=0
if [[ "${1:-}" == --check ]]; then check_only=1; shift; fi
org="${1:-}" image="${2:-}"
if (( check_only )); then
  (( $# == 1 )) || die "usage: webui-org-rollout.sh --check <org>"
else
  (( $# == 2 )) || die "usage: webui-org-rollout.sh <org> <image>"
fi
[[ "$org" =~ ^[a-z0-9][a-z0-9-]*$ ]] || die "bad org '$org'"

cfg="orgs/$org/config.toml"
[[ -f "$cfg" ]] || die "$org is not configured (no $cfg)"
if grep -qE '^[[:space:]]*webui[[:space:]]*=[[:space:]]*false' "$cfg"; then
  die "$org has opted out of the webui sidecar ([deploy].webui = false)"
fi
docker service inspect "${org}_core" >/dev/null 2>&1 \
  || die "$org is not provisioned (no ${org}_core service)"
docker service inspect "${org}_webui" >/dev/null 2>&1 \
  || die "$org has no webui sidecar (no ${org}_webui service); an org release does not provision one"
docker service ps "${org}_webui" --filter desired-state=running --format '{{.CurrentState}}' 2>/dev/null \
  | grep -q '^Running' || die "${org}_webui has no running task"

if (( check_only )); then
  echo "$org: configured, provisioned, sidecar running"
  exit 0
fi

[[ "$image" == *@sha256:* ]] || die "image '$image' is not pinned by digest"
pinned="$(_toml_str webui_image "$cfg")"
[[ "$pinned" == "$image" ]] \
  || die "$cfg pins '${pinned:-<nothing>}', not '$image'"
domain="$(_toml_str domain "$cfg")"; domain="${domain:-$(_toml_str domain base.toml)}"
[[ -n "$domain" ]] || die "no domain for $org"

# record — pin $image in the manager's shared checkout too, so a manual bin/deploy.sh from
# there (a core rollback) keeps the org on it. One key in one file, replaced atomically.
record() {
  local shared="${HL_OPS_CHECKOUT:-$HOME/hl-ops}/$cfg" tmp line="webui_image = \"$image\""
  [[ -f "$shared" && ! "$shared" -ef "$cfg" ]] || return 0
  tmp="$(mktemp "$shared.XXXXXX")" || return 1
  if grep -qE '^[[:space:]]*webui_image[[:space:]]*=' "$shared"; then
    sed "s|^[[:space:]]*webui_image[[:space:]]*=.*|$line|" "$shared" >"$tmp"
  elif grep -qE '^\[deploy\]' "$shared"; then
    sed "/^\[deploy\]/a $line" "$shared" >"$tmp"
  else
    { cat "$shared"; printf '\n[deploy]\n%s\n' "$line"; } >"$tmp"
  fi && chmod --reference="$shared" "$tmp" && mv "$tmp" "$shared" || { rm -f "$tmp"; return 1; }
}

# swap — put the sidecar on $image; if the swap landed but the org's public health check then
# fails, put the previous image back (swarm's own rollback only covers failures it sees).
swap() {
  local prev now
  prev="$(webui_state "$org")"; prev="${prev%%|*}"
  if fast_path "$org" "$image" "$domain"; then
    record || echo "WARNING: could not pin $image in the manager checkout; sync it before a manual deploy of $org" >&2
    return 0
  fi
  now="$(webui_state "$org")"; now="${now%%|*}"
  if [[ -n "$prev" && "$prev" != "$image" && "$now" == "$image" ]]; then
    echo "restoring ${org}_webui to $prev" >&2
    if fast_path "$org" "$prev" "$domain" >&2; then
      echo "RESTORED: ${org}_webui is back on $prev" >&2
    else
      echo "RESTORE FAILED: ${org}_webui may still be on $image; fix it by hand" >&2
    fi
  fi
  return 1
}

echo "webui org release: $org → $image"
rc=0; locked "${HL_FLEET_LOCK_WAIT:-900}" swap || rc=$?
(( rc != 75 )) || die "fleet lock stayed busy; re-run the release"
(( rc == 0 )) || die "${org}_webui did not come up healthy on $image"
echo "DEPLOYED: $org webui is on $image"
