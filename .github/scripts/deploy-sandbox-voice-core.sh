#!/usr/bin/env bash
# Authorized, code-only Sandbox candidate rollout. Never calls the general deploy,
# embedder, secrets or migration helpers. A schema change requires the normal workflow.
set -euo pipefail
# Reads, pulls, helper subprocesses and CAS writes must use the same manager daemon.
export DOCKER_HOST=unix:///var/run/docker.sock
unset DOCKER_CONTEXT DOCKER_TLS_VERIFY DOCKER_CERT_PATH
mode="${1:?preflight or apply required}"
expected="${2:-}"
candidate_tag=ghcr.io/seekmi-technologies/hidden-layer:main-ed0d42d
build_sha=ed0d42dcb8b8b65ef8a979e548190e7d9e84b4b2
old_sha=b63f73890e9bec1c251f8a6aa7eb9b41de21aea7
ops_root="$HOME/hl-ops"
service=sandbox_core
case "$mode" in
  preflight) [[ -z "$expected" ]] ;;
  apply) [[ "$expected" =~ ^ghcr\.io/seekmi-technologies/hidden-layer(:[a-zA-Z0-9_.-]+)?@sha256:[a-f0-9]{64}$ ]] ;;
  *) exit 2 ;;
esac
source "$ops_root/bin/_flock.sh"
[[ "${HL_FLEET_LOCK_HELD:-}" == 1 ]] || { echo 'REFUSING: fleet lock unavailable.' >&2; exit 1; }
api_version="$(timeout 15 docker version --format '{{.Server.APIVersion}}')"
[[ "$api_version" =~ ^1\.[0-9]{2,3}$ ]] || { echo 'REFUSING: unsupported Docker API version.' >&2; exit 1; }
current_image() {
  timeout 15 docker service inspect --format '{{.Spec.TaskTemplate.ContainerSpec.Image}}' "$service"
}
current_version() {
  timeout 15 docker service inspect --format '{{.Version.Index}}' "$service"
}
config_fingerprint() {
  # The JSON stays inside this pipe; emit only a hash, never env/config/secret fields.
  timeout 15 docker service inspect --format '{{json .Spec}}' "$service" | python3 -c '
import hashlib,json,sys
spec=json.load(sys.stdin)
del spec["TaskTemplate"]["ContainerSpec"]["Image"]
print(hashlib.sha256(json.dumps(spec,sort_keys=True).encode()).hexdigest())
'
}
image_update() {
  local version="$1" old_image="$2" new_image="$3" payload
  [[ "$version" =~ ^[0-9]+$ ]] || return 1
  payload="$(timeout 15 docker service inspect --format '{{json .}}' "$service" \
    | python3 -c '
import hashlib,json,sys
service=json.load(sys.stdin)
spec=service["Spec"]
if service["Version"]["Index"]!=int(sys.argv[1]) or spec["Name"]!="sandbox_core": sys.exit(1)
container=spec["TaskTemplate"]["ContainerSpec"]
if container.pop("Image")!=sys.argv[2]: sys.exit(1)
if hashlib.sha256(json.dumps(spec,sort_keys=True).encode()).hexdigest()!=sys.argv[4]: sys.exit(1)
container["Image"]=sys.argv[3]
print(json.dumps(spec))
' "$version" "$old_image" "$new_image" "$before_config")" || return 1
  # Engine's version query is the atomic guard; CLI update reads a fresh version and
  # would allow a concurrent image/config change between our check and its write.
  # Reuse the service's existing registry auth for this same repository; no key reads.
  printf '%s' "$payload" | curl --fail --silent --show-error --max-time 30 \
    --unix-socket /var/run/docker.sock -X POST -H 'Content-Type: application/json' \
    --data-binary @- "http://localhost/v$api_version/services/sandbox_core/update?version=$version&registryAuthFrom=spec" \
    >/dev/null
}
other_versions() {
  local ids
  ids="$(timeout 15 docker service ls -q)" || return 1
  [[ -n "$ids" ]] || return 1
  # Docker supplies IDs; batching keeps the time budget independent of fleet size.
  # shellcheck disable=SC2086
  timeout 15 docker service inspect --format '{{.Spec.Name}} {{.Version.Index}}' $ids \
    | LC_ALL=C sort | sed '/^sandbox_core /d'
}
live_image="$(current_image)"
[[ "$live_image" =~ ^ghcr\.io/seekmi-technologies/hidden-layer(:[a-zA-Z0-9_.-]+)?@sha256:[a-f0-9]{64}$ ]] \
  || { echo 'REFUSING: current Sandbox Core image has no immutable digest.' >&2; exit 1; }
[[ "$mode" == preflight || "$live_image" == "$expected" ]] \
  || { echo 'REFUSING: Sandbox Core image changed after preflight.' >&2; exit 1; }
expected="$live_image"
before_version="$(current_version)"
before_config="$(config_fingerprint)"
before="$(other_versions)"
[[ "$before" == *'sandbox_webui '* ]] || { echo 'REFUSING: Sandbox WebUI is absent.' >&2; exit 1; }
curl --fail --silent --show-error --max-time 10 https://sandbox.stevin.app/readyz >/dev/null
curl --fail --silent --show-error --max-time 10 https://sandbox.stevin.app/version \
  | python3 -c 'import json,sys; sys.exit(json.load(sys.stdin).get("build") != sys.argv[1])' "$old_sha"
timeout 180 docker pull "$candidate_tag" >/dev/null
candidate="$(timeout 15 docker image inspect --format '{{json .RepoDigests}}' "$candidate_tag" | python3 -c '
import json,re,sys
digests=[digest for digest in json.load(sys.stdin)
         if re.fullmatch(r"ghcr\.io/seekmi-technologies/hidden-layer@sha256:[a-f0-9]{64}", digest)]
if len(digests) != 1:
    sys.exit("Could not resolve the candidate to exactly one registry digest")
print(digests[0])
')"
actual_sha="$(timeout 15 docker image inspect --format '{{json .Config.Env}}' "$candidate" | python3 -c '
import json,sys
values=[v.split("=",1)[1] for v in json.load(sys.stdin) if v.startswith("HL_BUILD_SHA=")]
print(values[0] if len(values)==1 else "")
')"
[[ "$actual_sha" == "$build_sha" ]] || { echo 'REFUSING: candidate build SHA mismatch.' >&2; exit 1; }

# Reuse the existing source of truth for Sandbox DB coordinates/password. One read-only
# candidate process answers its schema contract; no db-upgrade or Alembic writes.
pg_env="$(timeout 180 bash -c 'source "$1"; hl_pg_env sandbox "$2"' _ \
  "$ops_root/bin/_pgenv.sh" "$candidate" | LC_ALL=C sort)"
live_pg_env="$(timeout 15 docker service inspect --format '{{json .Spec.TaskTemplate.ContainerSpec.Env}}' "$service" \
  | python3 -c '
import json,sys
keys={"HL_PG_HOST", "HL_PG_PORT", "HL_PG_DBNAME", "HL_PG_USER"}
rows=[v for v in json.load(sys.stdin) if v.split("=",1)[0] in keys]
if len(rows)!=4 or {v.split("=",1)[0] for v in rows}!=keys: sys.exit(1)
print("\n".join(sorted(rows)))
')"
[[ "$pg_env" == "$live_pg_env" ]] || { echo 'REFUSING: desired DB coordinates differ from live Sandbox.' >&2; exit 1; }
pw="$(timeout 30 bash -c 'source "$1"; hl_pg_password sandbox' _ "$ops_root/bin/_pgenv.sh")"
# shellcheck disable=SC2086
if ! state="$(timeout 90 docker run --rm --network hl-data $(printf ' -e %s' $pg_env) \
    -e HL_PG_PASSWORD="$pw" "$candidate" db-state 2>&1)"; then
  echo 'REFUSING: candidate DB state probe failed; raw output withheld.' >&2
  exit 1
fi
unset pw
schema_ok="$(printf '%s' "$state" | python3 -c '
import sys
rows={}
for line in sys.stdin:
    if "=" in line:
        key,value=line.rstrip("\n").split("=",1)
        if key in rows: sys.exit(1)
        rows[key]=value
head=rows.get("head", "")
ok=(rows.get("pending")=="0" and rows.get("downtime")=="0"
    and rows.get("ahead")=="" and head not in ("", "?", "none")
    and rows.get("applied")==head)
print("yes" if ok else "no")
')"
unset state
[[ "$schema_ok" == yes ]] || { echo 'REFUSING: schema is not compatible at zero pending migrations.' >&2; exit 1; }
[[ "$(current_image)" == "$expected" ]] || { echo 'REFUSING: Sandbox changed during preflight.' >&2; exit 1; }
[[ "$(other_versions)" == "$before" ]] || { echo 'REFUSING: shared service state changed during preflight.' >&2; exit 1; }
[[ "$(current_version)" == "$before_version" ]] || { echo 'REFUSING: Sandbox specification changed during preflight.' >&2; exit 1; }

printf 'Previous image: %s\nCandidate image: %s\n' "$expected" "$candidate"
echo 'PASS: Sandbox Core has no pending or incompatible database migrations.'
if [[ "$mode" == preflight ]]; then
  exit 0
fi

echo "Updating only sandbox_core to build $build_sha"
if ! image_update "$before_version" "$expected" "$candidate"; then
  echo 'Sandbox atomic update was refused or unacknowledged; inspect before retrying. No automatic overwrite.' >&2
  exit 1
fi
wait_ready() {
  local wanted_sha="$1" allow_rollback="${2:-0}" attempt rollout_state converged=0
  local deadline=$((SECONDS + 360))
  # Keep the old six-minute convergence budget (core has a 120s startup grace).
  while (( SECONDS < deadline )); do
    rollout_state="$(timeout 15 docker service inspect --format '{{.UpdateStatus.State}}' "$service")" || return 1
    case "$rollout_state" in
      completed) converged=1; break ;;
      rollback_completed)
        [[ "$allow_rollback" == 1 ]] || return 1
        converged=1; break ;;
      paused|rollback_paused) return 1 ;;
      rollback_started) [[ "$allow_rollback" == 1 ]] || return 1 ;;
    esac
    sleep 5
  done
  [[ "$converged" == 1 ]] || return 1
  for attempt in $(seq 1 12); do
    if curl --fail --silent --show-error --max-time 10 https://sandbox.stevin.app/readyz >/dev/null \
      && curl --fail --silent --show-error --max-time 10 https://sandbox.stevin.app/version \
        | python3 -c 'import json,sys; sys.exit(json.load(sys.stdin).get("build") != sys.argv[1])' "$wanted_sha"; then
      return 0
    fi
    sleep 5
  done
  return 1
}
healthy=0
if [[ "$(current_image)" == "$candidate" \
      && "$(config_fingerprint)" == "$before_config" ]] && wait_ready "$build_sha"; then
  healthy=1
fi
if [[ "$healthy" != 1 ]]; then
  # Do not overwrite an unrelated concurrent rollout. Swarm may already have rolled back.
  rollback_version="$(current_version)"
  if [[ "$(current_image)" == "$candidate" \
        && "$(config_fingerprint)" == "$before_config" ]]; then
    echo 'Candidate failed readiness/version checks; restoring only the captured Sandbox image.' >&2
    if ! image_update "$rollback_version" "$candidate" "$expected"; then
      echo 'Atomic rollback refused or unacknowledged; no overwrite attempted.' >&2
    fi
  fi
  if [[ "$(current_image)" == "$expected" ]] && wait_ready "$old_sha" 1; then
    echo 'Rollback verified: previous Sandbox build is ready.' >&2
  else
    echo 'Rollback NOT verified; operator inspection required.' >&2
  fi
  echo 'Sandbox candidate verification failed; inspect current state before another rollout.' >&2
  exit 1
fi
[[ "$(other_versions)" == "$before" ]] || { echo 'Shared service state drift detected; no shared rollback attempted.' >&2; exit 1; }
[[ "$(current_image)" == "$candidate" \
   && "$(config_fingerprint)" == "$before_config" ]] \
  || { echo 'Sandbox specification drift detected during verification.' >&2; exit 1; }
curl --fail --silent --show-error --max-time 10 https://sandbox.stevin.app/__webui/health >/dev/null
echo "PASS: Sandbox build $build_sha is ready; all other service versions are unchanged."
