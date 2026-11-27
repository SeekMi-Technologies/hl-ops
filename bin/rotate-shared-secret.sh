#!/usr/bin/env bash
# Rotate ONE in-use shared docker secret to the value now in shared/secrets.enc — the fleet-wide
# version of README §E's two-rollout rotation. Docker secrets are immutable and swarm refuses to
# remove one a service mounts, so `secrets.sh shared` alone just prints "kept … (in use)".
# If the docker secret does not exist yet, the same fan-out is the initial rollout: create it,
# then redeploy every provisioned org at its current image so render.py mounts it.
#
#   1. detach the secret from every service that mounts it (each rolls once, start-first; the
#      app sees the key as unset meanwhile, e.g. billing off for stripe_secret_key) — skipped
#      on first introduction, when no service can mount it yet,
#   2. `secrets.sh shared` — now free to create or remove + recreate it from the ciphertext,
#   3. remount: an org with orgs/<org>/ gets bin/deploy.sh at its CURRENT image (re-renders from
#      git, so it also picks up any other pending config); a stack hl-ops has no config for
#      (ad-hoc test stacks) gets a plain `--secret-add` with the same source/target.
#
# Needs SOPS_AGE_KEY in the environment (run it from .github/workflows/rotate-shared-secret.yml).
# realtime_api_key is refused: shared Live is create-only by design (README §E).
#
#   rotate-shared-secret.sh <key>
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# Hold the fleet mutex for the whole rotation (nested deploy.sh calls see HL_FLEET_LOCK_HELD):
# a deploy slipping in between detach and recreate would remount the OLD secret and block rm.
# shellcheck source=bin/_flock.sh
source "$HERE/bin/_flock.sh"
cd "$HERE"
KEY="${1:?usage: rotate-shared-secret.sh <key>}"
[[ "$KEY" =~ ^[a-z0-9_]+$ ]] || { echo "bad key '$KEY'" >&2; exit 2; }
[[ "$KEY" != realtime_api_key ]] || { echo "realtime_api_key is create-only; see README §E" >&2; exit 2; }

initial=0
if docker secret inspect "$KEY" >/dev/null 2>&1; then
  # Every service (any stack) that mounts it, with the in-container target it uses.
  mapfile -t users < <(docker service ls --format '{{.Name}}' | while read -r svc; do
    docker service inspect "$svc" --format \
      '{{range .Spec.TaskTemplate.ContainerSpec.Secrets}}{{.SecretName}} {{.File.Name}}{{"\n"}}{{end}}' \
      | awk -v k="$KEY" -v s="$svc" '$1==k {print s" "$2}'
  done)
  echo "services mounting $KEY: ${#users[@]}"

  # 1. Release.
  for entry in "${users[@]}"; do
    svc="${entry%% *}"
    echo "detach $KEY from $svc"
    docker service update --quiet --detach=false --secret-rm "$KEY" "$svc" >/dev/null
  done
else
  # First introduction of a shared key: no service can mount it yet, so there is nothing
  # to detach. Redeploy every provisioned org at its current image instead; render.py then
  # attaches the new secret wherever the org has no per-org override.
  initial=1
  users=()
  for dir in orgs/*; do
    [[ -d "$dir" ]] || continue
    org="${dir#orgs/}"
    docker service inspect "${org}_core" >/dev/null 2>&1 || continue
    users+=("${org}_core $KEY")
  done
  echo "initial rollout of $KEY to ${#users[@]} provisioned org cores"
fi

# 2. Create/recreate from ciphertext; insist it really was created or rotated, not kept.
out="$("$HERE/bin/secrets.sh" shared)"
printf '%s\n' "$out" | grep -v "^  \(kept\|skip\|rotated\|secret\) " || true
printf '%s\n' "$out" | grep -qE "^  (rotated|secret) $KEY\$" || {
  echo "secrets.sh did not create or rotate $KEY:" >&2; printf '%s\n' "$out" | grep " $KEY" >&2; exit 1; }
if (( initial )); then echo "created $KEY"; else echo "rotated $KEY"; fi

# 3. Remount, failing at the end (not the first error) so one bad org can't strand the rest
#    without the secret.
failed=()
for entry in "${users[@]}"; do
  svc="${entry%% *}" target="${entry#* }"
  stack="${svc%_*}"
  if [[ "$svc" == "${stack}_core" && -d "orgs/$stack" ]]; then
    image="$(docker service inspect --format '{{ (index .Spec.TaskTemplate.ContainerSpec.Image) }}' "$svc")"
    echo "::group::redeploy $stack @ $image"
    "$HERE/bin/deploy.sh" "$stack" "$image" || failed+=("$stack")
    echo "::endgroup::"
  else
    echo "remount $KEY on $svc (no hl-ops config)"
    docker service update --quiet --detach=false \
      --secret-add "source=$KEY,target=$target" "$svc" >/dev/null || failed+=("$svc")
  fi
done

if (( ${#failed[@]} )); then
  echo "FAILED to remount $KEY on: ${failed[*]}" >&2
  exit 1
fi
if (( initial )); then
  echo "done: $KEY created and rolled out to ${#users[@]} org cores"
else
  echo "done: $KEY rotated and remounted on ${#users[@]} services"
fi
