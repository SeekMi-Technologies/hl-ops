#!/usr/bin/env bash
# Rotate ONE in-use shared docker secret to the value now in shared/secrets.enc — the fleet-wide
# version of README §E's two-rollout rotation. Docker secrets are immutable and swarm refuses to
# remove one a service mounts, so `secrets.sh shared` alone just prints "kept … (in use)".
# Mode `initial` is the first-fleet-rollout fan-out: create or recreate the docker secret, then
# redeploy every provisioned org at its current image so render.py mounts it. It is explicit because
# provisioning a new org can create the docker secret before older orgs have ever mounted it.
#
#   1. detach the secret from every service that mounts it (each rolls once, start-first; the
#      app sees the key as unset meanwhile, e.g. billing off for stripe_secret_key) — skipped
#      when it does not exist yet,
#   2. `secrets.sh shared` — now free to create or remove + recreate it from the ciphertext,
#   3. remount: an org with orgs/<org>/ gets bin/deploy.sh at its CURRENT image (re-renders from
#      git, so it also picks up any other pending config); a stack hl-ops has no config for
#      (ad-hoc test stacks) gets a plain `--secret-add` with the same source/target.
#
# Needs SOPS_AGE_KEY in the environment (run it from .github/workflows/rotate-shared-secret.yml).
# realtime_api_key is refused: shared Live is create-only by design (README §E).
#
#   rotate-shared-secret.sh <key> [rotate|initial]
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# Hold the fleet mutex for the whole rotation (nested deploy.sh calls see HL_FLEET_LOCK_HELD):
# a deploy slipping in between detach and recreate would remount the OLD secret and block rm.
# shellcheck source=bin/_flock.sh
source "$HERE/bin/_flock.sh"
cd "$HERE"
KEY="${1:?usage: rotate-shared-secret.sh <key> [rotate|initial]}"
ROLLOUT_MODE="${2:-rotate}"
[[ "$ROLLOUT_MODE" == rotate || "$ROLLOUT_MODE" == initial ]] || {
  echo "usage: rotate-shared-secret.sh <key> [rotate|initial]" >&2; exit 2; }
[[ "$KEY" =~ ^[a-z0-9_]+$ ]] || { echo "bad key '$KEY'" >&2; exit 2; }
[[ "$KEY" != realtime_api_key ]] || { echo "realtime_api_key is create-only; see README §E" >&2; exit 2; }

initial=0
current_users=()
if docker secret inspect "$KEY" >/dev/null 2>&1; then
  # Every service (any stack) that mounts it, with the in-container target it uses.
  mapfile -t current_users < <(docker service ls --format '{{.Name}}' | while read -r svc; do
    docker service inspect "$svc" --format \
      '{{range .Spec.TaskTemplate.ContainerSpec.Secrets}}{{.SecretName}} {{.File.Name}}{{"\n"}}{{end}}' \
      | awk -v k="$KEY" -v s="$svc" '$1==k {print s" "$2}'
  done)
elif [[ "$ROLLOUT_MODE" == rotate ]]; then
  echo "shared docker secret '$KEY' doesn't exist; run mode 'initial' for its first fleet rollout" >&2
  exit 1
fi

if [[ "$ROLLOUT_MODE" == initial ]]; then
  # First fleet rollout. The docker secret can already exist if a newly provisioned org caused
  # secrets.sh to create it, so key existence alone cannot decide whether older orgs need a roll.
  initial=1
  users=()
  declare -A user_seen=()
  for dir in orgs/*; do
    [[ -d "$dir" ]] || continue
    org="${dir#orgs/}"
    svc="${org}_core"
    docker service inspect "$svc" >/dev/null 2>&1 || continue
    users+=("$svc $KEY")
    user_seen["$svc"]=1
  done
  # Keep ad-hoc consumers outside orgs/ on the remount list too.
  for entry in "${current_users[@]}"; do
    svc="${entry%% *}"
    [[ -n "${user_seen[$svc]-}" ]] || users+=("$entry")
  done
  echo "initial rollout of $KEY to ${#users[@]} services"
else
  users=("${current_users[@]}")
  echo "services mounting $KEY: ${#users[@]}"
fi

# 1. Release whichever services currently mount it. In initial mode this is usually empty, but
# may include newly provisioned orgs that already picked up the same ciphertext value.
for entry in "${current_users[@]}"; do
  svc="${entry%% *}"
  echo "detach $KEY from $svc"
  docker service update --quiet --detach=false --secret-rm "$KEY" "$svc" >/dev/null
done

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
