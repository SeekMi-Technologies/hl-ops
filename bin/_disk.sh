#!/usr/bin/env bash
# Sourced helper — keep the manager's root disk from filling with app images.
#
# deploy.sh/provision.sh `docker run` the org's image on the manager (render.py, the
# db-plan/upgrade one-shots), so every deploy leaves ~0.9 GB of hidden-layer image behind.
# Nothing removed them; the root disk is shared with /srv/shared-postgres, and twice
# (2026-09-29, 2026-10-16) it hit 100% and took shared Postgres — and with it EVERY org —
# down. So each op first drops the hidden-layer images nothing uses, then refuses to start
# if the disk is still short, before it pulls anything.
#
#   source "$HERE/bin/_disk.sh"
#   hl_disk_preflight "$IMAGE_TAG"
#
# Tunables: HL_MIN_FREE_GB (default 3), HL_APP_IMAGE_REPO (the repo whose images are ours
# to prune).
HL_APP_IMAGE_REPO="${HL_APP_IMAGE_REPO:-ghcr.io/seekmi-technologies/hidden-layer}"

# hl_prune_app_images <keep-ref>... — remove every app image except the ones named and
# base.toml's pinned embedder image. Plain `docker image rm` (no -f): an image any
# container uses, running or stopped, is refused by the daemon and simply stays.
hl_prune_app_images() {
  local here keep ref id embedder
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  embedder="$(sed -n 's/^[[:space:]]*embedder_image[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' \
    "$here/base.toml" 2>/dev/null | head -1)"
  keep=" $* $embedder "
  while read -r ref id; do
    [[ -n "$ref" ]] || continue
    [[ "$keep" == *" $ref "* ]] && continue
    # An untagged layer set has no name to keep or remove by — use its id.
    [[ "$ref" == *":<none>" ]] && ref="$id"
    docker image rm "$ref" >/dev/null 2>&1 && echo "pruned $ref" || true
  done < <(docker image ls --format '{{.Repository}}:{{.Tag}} {{.ID}}' "$HL_APP_IMAGE_REPO" 2>/dev/null)
}

# hl_disk_preflight <keep-ref>... — prune, then exit 1 when / still has under
# HL_MIN_FREE_GB free. Fail-closed on purpose: a deploy that cannot fit its image is
# exactly the deploy that would push shared Postgres over the edge.
hl_disk_preflight() {
  local min_gb="${HL_MIN_FREE_GB:-3}" avail_kb
  hl_prune_app_images "$@"
  avail_kb="$(df -Pk / | awk 'NR==2 {print $4}')"
  if [[ "$avail_kb" =~ ^[0-9]+$ ]] && (( avail_kb < min_gb * 1024 * 1024 )); then
    echo "only $(( avail_kb / 1024 )) MiB free on / (need ${min_gb} GiB) — refusing to" \
         "pull more images next to shared Postgres. Free space on the manager first" \
         "(docker system df)." >&2
    exit 1
  fi
}
