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

# hl_prune_app_images <keep-ref>... — remove every app image except the ones named,
# base.toml's pinned embedder image, and every image a swarm service is currently set to run.
# Kept by image ID, not by name: an image pulled by digest (`repo:tag@sha256:…`, which is how
# deploy.sh and swarm reference them) lists as `repo:<none>`, so a name match never kept it —
# every deploy deleted the very image it was about to run, and every org re-pulled ~1.3 GB
# even when the previous org had just pulled the same one. Keeping what services use bounds
# the set at one image per distinct core tag in the fleet (layers are shared).
# Plain `docker image rm` (no -f): an image any container uses is refused and simply stays.
hl_prune_app_images() {
  local here ref id embedder keep_ids="" k
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  embedder="$(sed -n 's/^[[:space:]]*embedder_image[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' \
    "$here/base.toml" 2>/dev/null | head -1)"
  local -a keep=("$@" "$embedder")
  # The SPEC image (`service ls` drops the digest, and a digest-pulled image has no tag).
  local services
  services="$(docker service ls -q 2>/dev/null || true)"
  if [[ -n "$services" ]]; then
    # shellcheck disable=SC2086 # service IDs, deliberately split
    while read -r k; do [[ -n "$k" ]] && keep+=("$k"); done < <(docker service inspect $services \
      --format '{{.Spec.TaskTemplate.ContainerSpec.Image}}' 2>/dev/null || true)
  fi
  for k in "${keep[@]}"; do
    [[ -n "$k" ]] || continue
    id="$(docker image inspect --format '{{.Id}}' "$k" 2>/dev/null || true)"
    [[ -n "$id" ]] && keep_ids+=" $id"
  done
  keep_ids+=" "
  local keep_refs=" ${keep[*]} "
  while read -r ref id; do
    [[ -n "$ref" ]] || continue
    [[ "$keep_refs" == *" $ref "* || "$keep_ids" == *" $id "* ]] && continue
    # An untagged layer set has no name to keep or remove by — use its id.
    [[ "$ref" == *":<none>" ]] && ref="$id"
    docker image rm "$ref" >/dev/null 2>&1 && echo "pruned $ref" || true
  done < <(docker image ls --no-trunc --format '{{.Repository}}:{{.Tag}} {{.ID}}' "$HL_APP_IMAGE_REPO" 2>/dev/null)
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
