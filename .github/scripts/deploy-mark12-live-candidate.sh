#!/usr/bin/env bash
# Guarded GPT-Live candidate rollout for MARK12 only. It migrates only MARK12's
# database, changes only mark12_core's image plus the five approved voice env keys,
# and never invokes the shared embedder, fleet secret refresh, or another org stack.
set -euo pipefail

export DOCKER_HOST=unix:///var/run/docker.sock
unset DOCKER_CONTEXT DOCKER_TLS_VERIFY DOCKER_CERT_PATH

candidate="${1:?candidate digest required}"
expected="${2:?expected current digest required}"
build_sha="${3:?full candidate build SHA required}"
protocol="${4:?voice protocol required}"
live_model="${5:?Live model required}"
hide_enabled="${6:?HIDE flag required}"
max_seconds="${7:?maximum session seconds required}"
daily_seconds="${8:?daily Live seconds required}"

for image in "$candidate" "$expected"; do
  [[ "$image" =~ ^ghcr\.io/seekmi-technologies/hidden-layer@sha256:[a-f0-9]{64}$ ]] \
    || { echo 'REFUSING: images must be immutable hidden-layer digests.' >&2; exit 2; }
done
[[ "$build_sha" =~ ^[a-f0-9]{40}$ ]] \
  || { echo 'REFUSING: invalid build SHA.' >&2; exit 2; }
[[ "$protocol" == live && "$live_model" == gpt-live-1 && "$hide_enabled" == false ]] \
  || { echo 'REFUSING: this path is only for isolated GPT-Live A0.' >&2; exit 2; }
[[ "$max_seconds" =~ ^[0-9]+$ && "$daily_seconds" =~ ^[0-9]+$ ]] \
  || { echo 'REFUSING: voice limits must be positive integers.' >&2; exit 2; }
(( max_seconds >= 60 && max_seconds <= 1800 && daily_seconds >= max_seconds \
   && daily_seconds <= 14400 )) \
  || { echo 'REFUSING: MARK12 Live limits exceed the approved staging envelope.' >&2; exit 2; }

ops_root="${HL_OPS_ROOT:-$HOME/hl-ops}"
service=mark12_core
api_version="$(timeout 15 docker version --format '{{.Server.APIVersion}}')"
[[ "$api_version" =~ ^1\.[0-9]{2,3}$ ]] \
  || { echo 'REFUSING: unsupported Docker API version.' >&2; exit 1; }

current_image() {
  timeout 15 docker service inspect --format '{{.Spec.TaskTemplate.ContainerSpec.Image}}' "$service"
}
current_version() {
  timeout 15 docker service inspect --format '{{.Version.Index}}' "$service"
}
other_versions() {
  local ids
  ids="$(timeout 15 docker service ls -q)" || return 1
  [[ -n "$ids" ]] || return 1
  # shellcheck disable=SC2086
  timeout 15 docker service inspect --format '{{.Spec.Name}} {{.Version.Index}}' $ids \
    | LC_ALL=C sort | sed '/^mark12_core /d'
}
voice_settings() {
  timeout 15 docker service inspect --format '{{json .Spec.TaskTemplate.ContainerSpec.Env}}' "$service" \
    | python3 -c '
import json,sys
keys={
 "HL_REALTIME_PROTOCOL", "HL_REALTIME_LIVE_MODEL", "HL_REALTIME_HIDE_ENABLED",
 "HL_REALTIME_MAX_SESSION_SECONDS", "HL_REALTIME_LIVE_DAILY_SECONDS_LIMIT",
}
found={}
for item in json.load(sys.stdin) or []:
    key,sep,value=item.partition("=")
    if key in keys:
        if not sep or key in found: sys.exit(1)
        found[key]=value
print(json.dumps({key: found.get(key) for key in sorted(keys)}, separators=(",",":")))
'
}
failure_action() {
  timeout 15 docker service inspect --format '{{json .Spec.UpdateConfig}}' "$service" \
    | python3 -c 'import json,sys; print((json.load(sys.stdin) or {}).get("FailureAction", "pause"))'
}

desired_settings="$(python3 -c '
import json,sys
print(json.dumps({
 "HL_REALTIME_PROTOCOL": sys.argv[1],
 "HL_REALTIME_LIVE_MODEL": sys.argv[2],
 "HL_REALTIME_HIDE_ENABLED": sys.argv[3],
 "HL_REALTIME_MAX_SESSION_SECONDS": sys.argv[4],
 "HL_REALTIME_LIVE_DAILY_SECONDS_LIMIT": sys.argv[5],
}, separators=(",",":"), sort_keys=True))
' "$protocol" "$live_model" "$hide_enabled" "$max_seconds" "$daily_seconds")"

update_core() {
  local version="$1" old_image="$2" new_image="$3" settings_json="$4" action="$5" payload
  [[ "$version" =~ ^[0-9]+$ && "$action" =~ ^(pause|continue|rollback)$ ]] || return 1
  payload="$(timeout 15 docker service inspect --format '{{json .}}' "$service" \
    | python3 -c '
import json,sys
service=json.load(sys.stdin)
version=int(sys.argv[1]); old_image=sys.argv[2]; new_image=sys.argv[3]
settings=json.loads(sys.argv[4]); action=sys.argv[5]
if service["Version"]["Index"] != version or service["Spec"]["Name"] != "mark12_core": sys.exit(1)
spec=service["Spec"]; container=spec["TaskTemplate"]["ContainerSpec"]
if container.get("Image") != old_image: sys.exit(1)
allowed=set(settings); kept=[]; seen=set()
for item in container.get("Env") or []:
    key,sep,_=item.partition("=")
    if not sep or key in seen: sys.exit(1)
    seen.add(key)
    if key not in allowed: kept.append(item)
for key in sorted(allowed):
    value=settings[key]
    if value is not None: kept.append(f"{key}={value}")
container["Env"]=kept; container["Image"]=new_image
spec.setdefault("UpdateConfig", {})["FailureAction"]=action
print(json.dumps(spec, separators=(",",":")))
' "$version" "$old_image" "$new_image" "$settings_json" "$action")" || return 1
  printf '%s' "$payload" | curl --fail --silent --max-time 30 \
    --unix-socket /var/run/docker.sock -X POST -H 'Content-Type: application/json' \
    --data-binary @- \
    "http://localhost/v$api_version/services/mark12_core/update?version=$version&registryAuthFrom=spec" \
    >/dev/null
}

wait_ready() {
  local wanted_sha="$1" deadline=$((SECONDS + 360)) state="" attempt
  while (( SECONDS < deadline )); do
    state="$(timeout 15 docker service inspect --format '{{.UpdateStatus.State}}' "$service")" || return 1
    case "$state" in
      completed) break ;;
      paused|rollback_started|rollback_paused|rollback_completed) return 1 ;;
    esac
    sleep 5
  done
  [[ "$state" == completed ]] || return 1
  for attempt in $(seq 1 12); do
    if curl --fail --silent --show-error --max-time 10 https://mark12.hl.olatech.ai/readyz >/dev/null \
      && curl --fail --silent --show-error --max-time 10 https://mark12.hl.olatech.ai/version \
        | python3 -c 'import json,sys; sys.exit(json.load(sys.stdin).get("build") != sys.argv[1])' "$wanted_sha"; then
      return 0
    fi
    sleep 5
  done
  return 1
}

[[ "$(current_image)" == "$expected" ]] \
  || { echo 'REFUSING: MARK12 image changed.' >&2; exit 1; }
before_version="$(current_version)"
before_other="$(other_versions)"
[[ "$before_other" == *'embedder '* ]] \
  || { echo 'REFUSING: shared embedder is absent.' >&2; exit 1; }
before_settings="$(voice_settings)"
before_failure_action="$(failure_action)"

timeout 180 docker pull "$candidate" >/dev/null
actual_sha="$(timeout 15 docker image inspect --format '{{json .Config.Env}}' "$candidate" | python3 -c '
import json,sys
values=[v.split("=",1)[1] for v in json.load(sys.stdin) if v.startswith("HL_BUILD_SHA=")]
print(values[0] if len(values)==1 else "")
')"
[[ "$actual_sha" == "$build_sha" ]] \
  || { echo 'REFUSING: candidate build SHA mismatch.' >&2; exit 1; }

# Reuse the live MARK12 database coordinates and secret without printing either.
pg_env="$(timeout 180 bash -c 'source "$1"; hl_pg_env mark12 "$2"' _ \
  "$ops_root/bin/_pgenv.sh" "$candidate" | LC_ALL=C sort)"
live_pg_env="$(timeout 15 docker service inspect --format '{{json .Spec.TaskTemplate.ContainerSpec.Env}}' "$service" \
  | python3 -c '
import json,sys
keys={"HL_PG_HOST","HL_PG_PORT","HL_PG_DBNAME","HL_PG_USER"}
rows=[v for v in json.load(sys.stdin) if v.partition("=")[0] in keys]
if len(rows)!=4 or {v.partition("=")[0] for v in rows}!=keys: sys.exit(1)
print("\n".join(sorted(rows)))
')"
[[ "$pg_env" == "$live_pg_env" ]] \
  || { echo 'REFUSING: desired DB coordinates differ from live MARK12.' >&2; exit 1; }
pw="$(timeout 30 bash -c 'source "$1"; hl_pg_password mark12' _ "$ops_root/bin/_pgenv.sh")"
# shellcheck disable=SC2086
hl_candidate() {
  timeout 180 docker run --rm --network hl-data $(printf ' -e %s' $pg_env) \
    -e HL_PG_PASSWORD="$pw" "$candidate" "$@"
}

plan_out="$(hl_candidate db-plan)"
[[ "$plan_out" =~ pending=([0-9]+)\ downtime=([01]) ]] \
  || { echo 'REFUSING: candidate migration plan is not parseable.' >&2; exit 1; }
pending="${BASH_REMATCH[1]}"; downtime="${BASH_REMATCH[2]}"
(( downtime == 0 )) \
  || { echo 'REFUSING: MARK12 Live candidate unexpectedly requires downtime.' >&2; exit 1; }
hl_candidate db-check
dump=""
if (( pending > 0 )); then
  # shellcheck disable=SC2086
  export $pg_env HL_PG_PASSWORD="$pw"
  dump="$(timeout 300 "$ops_root/bin/db-backup.sh" mark12 "$candidate" \
    | sed -n 's/^backed up [^:]*: \([^ ]*\) .*/\1/p')"
  [[ -n "$dump" ]] || { echo 'REFUSING: pre-migration backup was not verified.' >&2; exit 1; }
  hl_candidate db-upgrade
fi

state="$(hl_candidate db-state)"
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
unset state pw HL_PG_PASSWORD
[[ "$schema_ok" == yes ]] \
  || { echo 'REFUSING: migrated schema did not verify at candidate head.' >&2; exit 1; }

[[ "$(current_image)" == "$expected" && "$(current_version)" == "$before_version" ]] \
  || { echo 'REFUSING: MARK12 changed during migration preflight.' >&2; exit 1; }
[[ "$(other_versions)" == "$before_other" ]] \
  || { echo 'REFUSING: shared service state changed during preflight.' >&2; exit 1; }

echo "Updating only mark12_core to GPT-Live build $build_sha"
update_core "$before_version" "$expected" "$candidate" "$desired_settings" pause \
  || { echo 'REFUSING: atomic MARK12 update was not acknowledged.' >&2; exit 1; }

if ! wait_ready "$build_sha"; then
  echo 'GPT-Live candidate failed; restoring previous voice settings on the compatible candidate image.' >&2
  recovery_version="$(current_version)"
  if [[ "$(current_image)" == "$candidate" ]] \
    && update_core "$recovery_version" "$candidate" "$candidate" "$before_settings" "$before_failure_action" \
    && wait_ready "$build_sha"; then
    echo 'MARK12 recovered on the compatible candidate image with its previous Realtime settings.' >&2
  else
    echo 'MARK12 recovery was not verified; operator inspection is required.' >&2
  fi
  [[ -z "$dump" ]] || echo "Pre-migration backup retained: $dump" >&2
  exit 1
fi

# Restore the service's normal future rollout policy after the candidate is proven healthy.
final_version="$(current_version)"
update_core "$final_version" "$candidate" "$candidate" "$desired_settings" "$before_failure_action" \
  || { echo 'MARK12 is healthy, but restoring its rollout policy failed.' >&2; exit 1; }

[[ "$(current_image)" == "$candidate" && "$(voice_settings)" == "$desired_settings" ]] \
  || { echo 'MARK12 image or voice settings drifted after verification.' >&2; exit 1; }
[[ "$(other_versions)" == "$before_other" ]] \
  || { echo 'Shared service state drift detected; no shared rollback attempted.' >&2; exit 1; }
curl --fail --silent --show-error --max-time 10 https://mark12.hl.olatech.ai/readyz >/dev/null
curl --fail --silent --show-error --max-time 10 https://mark12.hl.olatech.ai/version \
  | python3 -c 'import json,sys; sys.exit(json.load(sys.stdin).get("build") != sys.argv[1])' "$build_sha"
echo "PASS: MARK12 GPT-Live build $build_sha is ready; all other service versions are unchanged."
[[ -z "$dump" ]] || echo "Pre-migration backup retained: $dump"
