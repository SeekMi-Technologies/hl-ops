#!/usr/bin/env bash
# Guarded GPT-Live A1 candidate rollout for MARK13 only. It verifies MARK13's
# database compatibility, changes only mark13_core's image plus the approved voice env keys,
# and never invokes the shared embedder, fleet secret refresh, or another org stack.
set -euo pipefail

export DOCKER_HOST=unix:///var/run/docker.sock
unset DOCKER_CONTEXT DOCKER_TLS_VERIFY DOCKER_CERT_PATH

payload_path="${1:?0600 deployment payload required}"
[[ -f "$payload_path" ]] || { echo 'REFUSING: deployment payload is missing.' >&2; exit 2; }
payload_ok="$(python3 - "$payload_path" <<'PY'
import json
import sys
from urllib.parse import urlsplit

keys = (
    "candidate", "expected", "build_sha", "allow_migration", "protocol", "live_model",
    "hide_enabled", "max_seconds", "daily_seconds", "github_authors", "audio_recording_enabled",
    "media_upload_origins", "pgenv_sha", "dbbackup_sha", "sops_age_key",
)
try:
    with open(sys.argv[1], encoding="utf-8") as handle:
        payload = json.load(handle)
except (OSError, TypeError, ValueError):
    raise SystemExit(2)
if not isinstance(payload, dict) or set(payload) != set(keys):
    print("no")
    raise SystemExit
for key in keys:
    value = payload[key]
    valid = isinstance(value, dict) if key == "github_authors" else isinstance(value, str)
    if not valid or (isinstance(value, str) and "\0" in value):
        print("no")
        raise SystemExit
if payload["audio_recording_enabled"] not in ("true", "false"):
    print("no")
    raise SystemExit
try:
    origins = json.loads(payload["media_upload_origins"])
    if not isinstance(origins, list) or not origins:
        raise ValueError
    for origin in origins:
        if not isinstance(origin, str):
            raise ValueError
        parsed = urlsplit(origin)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username
                or parsed.password or parsed.port not in (None, 443)
                or parsed.path or parsed.query or parsed.fragment):
            raise ValueError
except (TypeError, ValueError):
    print("no")
    raise SystemExit
print("yes")
PY
)"
[[ "$payload_ok" == yes ]] \
  || { echo 'REFUSING: deployment payload is incomplete.' >&2; exit 2; }
payload_value() {
  python3 - "$payload_path" "$1" <<'PY'
import json
import sys
with open(sys.argv[1], encoding="utf-8") as handle:
    value = json.load(handle)[sys.argv[2]]
if isinstance(value, dict):
    value = json.dumps(value, separators=(",", ":"), sort_keys=True)
sys.stdout.write(value)
PY
}
candidate="$(payload_value candidate)"
expected="$(payload_value expected)"
build_sha="$(payload_value build_sha)"
allow_migration="$(payload_value allow_migration)"
protocol="$(payload_value protocol)"
live_model="$(payload_value live_model)"
hide_enabled="$(payload_value hide_enabled)"
max_seconds="$(payload_value max_seconds)"
daily_seconds="$(payload_value daily_seconds)"
github_authors="$(payload_value github_authors)"
audio_recording_enabled="$(payload_value audio_recording_enabled)"
media_upload_origins="$(payload_value media_upload_origins)"
pgenv_sha="$(payload_value pgenv_sha)"
dbbackup_sha="$(payload_value dbbackup_sha)"
export SOPS_AGE_KEY="$(payload_value sops_age_key)"

for image in "$candidate" "$expected"; do
  [[ "$image" =~ ^ghcr\.io/seekmi-technologies/hidden-layer@sha256:[a-f0-9]{64}$ ]] \
    || { echo 'REFUSING: images must be immutable hidden-layer digests.' >&2; exit 2; }
done
[[ "$build_sha" =~ ^[a-f0-9]{40}$ ]] \
  || { echo 'REFUSING: invalid build SHA.' >&2; exit 2; }
[[ "$allow_migration" == true || "$allow_migration" == false ]] \
  || { echo 'REFUSING: migration authorization must be true or false.' >&2; exit 2; }
[[ "$pgenv_sha" =~ ^[a-f0-9]{64}$ ]] \
  || { echo 'REFUSING: invalid hl-ops helper fingerprint.' >&2; exit 2; }
[[ "$dbbackup_sha" =~ ^[a-f0-9]{64}$ ]] \
  || { echo 'REFUSING: invalid backup helper fingerprint.' >&2; exit 2; }
[[ "$protocol" == live && "$live_model" == gpt-live-1 && "$hide_enabled" == true ]] \
  || { echo 'REFUSING: this path is only for GPT-Live A1 with HIDE enabled.' >&2; exit 2; }
[[ "$max_seconds" =~ ^[0-9]+$ && "$daily_seconds" =~ ^[0-9]+$ ]] \
  || { echo 'REFUSING: voice limits must be positive integers.' >&2; exit 2; }
(( max_seconds >= 60 && max_seconds <= 1800 && daily_seconds >= max_seconds \
   && daily_seconds <= 14400 )) \
  || { echo 'REFUSING: MARK13 Live limits exceed the approved staging envelope.' >&2; exit 2; }
authors_ok="$(python3 -c '
import json,re,sys
try: value=json.loads(sys.argv[1])
except (TypeError, ValueError): print("no"); raise SystemExit
valid=(isinstance(value, dict)
       and all(isinstance(key, str) and re.fullmatch(r"ou_[A-Za-z0-9]+", key)
               and isinstance(login, str)
               and re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", login)
               for key,login in value.items()))
print("yes" if valid else "no")
' "$github_authors")"
[[ "$authors_ok" == yes ]] \
  || { echo 'REFUSING: MARK13 has an invalid Feishu-to-GitHub binding map.' >&2; exit 2; }

ops_root="${HL_OPS_ROOT:-$HOME/hl-ops}"
actual_pgenv_sha="$(sha256sum "$ops_root/bin/_pgenv.sh" | cut -d' ' -f1)"
[[ "$actual_pgenv_sha" == "$pgenv_sha" ]] \
  || { echo 'REFUSING: manager hl-ops helper differs from the reviewed main.' >&2; exit 1; }
actual_dbbackup_sha="$(sha256sum "$ops_root/bin/db-backup.sh" | cut -d' ' -f1)"
[[ "$actual_dbbackup_sha" == "$dbbackup_sha" ]] \
  || { echo 'REFUSING: manager backup helper differs from the reviewed main.' >&2; exit 1; }
service=mark13_core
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
    | LC_ALL=C sort | sed '/^mark13_core /d'
}
mark12_fingerprint() {
  timeout 15 docker service inspect --format '{{json .}}' mark12_core \
    | python3 -c '
import hashlib,json,sys
service=json.load(sys.stdin)
if service.get("Spec", {}).get("Name") != "mark12_core": sys.exit(1)
view={"id":service.get("ID"), "version":service.get("Version", {}).get("Index"),
      "spec":service.get("Spec")}
if not view["id"] or not isinstance(view["version"], int): sys.exit(1)
canonical=json.dumps(view, separators=(",",":"), sort_keys=True).encode()
print(hashlib.sha256(canonical).hexdigest())
'
}
voice_settings() {
  timeout 15 docker service inspect --format '{{json .Spec.TaskTemplate.ContainerSpec.Env}}' "$service" \
    | python3 -c '
import json,sys
keys={
 "HL_REALTIME_PROTOCOL", "HL_REALTIME_LIVE_MODEL", "HL_REALTIME_HIDE_ENABLED",
 "HL_REALTIME_MAX_SESSION_SECONDS", "HL_REALTIME_LIVE_DAILY_SECONDS_LIMIT",
 "HL_GITHUB_AUTHORS", "HL_REALTIME_AUDIO_RECORDING_ENABLED",
 "HL_LANGFUSE_MEDIA_UPLOAD_ORIGINS",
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
core_invariants() {
  timeout 15 docker service inspect --format '{{json .Spec.TaskTemplate}}' "$service" \
    | python3 -c '
import json,sys
task=json.load(sys.stdin)
placement=(task.get("Placement") or {}).get("Constraints") or []
resources=task.get("Resources") or {}
limits=(resources.get("Limits") or {}).get("MemoryBytes")
reservations=(resources.get("Reservations") or {}).get("MemoryBytes")
if "node.labels.landlock==true" not in placement: sys.exit(1)
if limits != 1280 * 1024 * 1024 or reservations != 768 * 1024 * 1024: sys.exit(1)
print(json.dumps({"placement":placement,"resources":resources}, separators=(",",":"), sort_keys=True))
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
 "HL_GITHUB_AUTHORS": sys.argv[6],
 "HL_REALTIME_AUDIO_RECORDING_ENABLED": sys.argv[7],
 "HL_LANGFUSE_MEDIA_UPLOAD_ORIGINS": sys.argv[8],
}, separators=(",",":"), sort_keys=True))
' "$protocol" "$live_model" "$hide_enabled" "$max_seconds" "$daily_seconds" "$github_authors" \
  "$audio_recording_enabled" "$media_upload_origins")"

update_core() {
  local version="$1" old_image="$2" new_image="$3" settings_json="$4" action="$5" payload
  [[ "$version" =~ ^[0-9]+$ && "$action" =~ ^(pause|continue|rollback)$ ]] || return 1
  payload="$(timeout 15 docker service inspect --format '{{json .}}' "$service" \
    | python3 -c '
import json,sys
service=json.load(sys.stdin)
version=int(sys.argv[1]); old_image=sys.argv[2]; new_image=sys.argv[3]
settings=json.loads(sys.argv[4]); action=sys.argv[5]
if service["Version"]["Index"] != version or service["Spec"]["Name"] != "mark13_core": sys.exit(1)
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
    "http://localhost/v$api_version/services/mark13_core/update?version=$version&registryAuthFrom=spec" \
    >/dev/null
}

wait_ready() {
  local wanted_sha="$1" deadline=$((SECONDS + 360)) state=""
  while (( SECONDS < deadline )); do
    state="$(timeout 15 docker service inspect --format '{{.UpdateStatus.State}}' "$service")" || return 1
    case "$state" in
      completed) break ;;
      paused|rollback_started|rollback_paused|rollback_completed) return 1 ;;
    esac
    sleep 5
  done
  [[ "$state" == completed ]] || return 1
  public_ready "$wanted_sha"
}

public_ready() {
  local wanted_sha="$1" attempt
  for attempt in $(seq 1 12); do
    if curl --fail --silent --show-error --max-time 10 https://mark13.hl.olatech.ai/readyz >/dev/null \
      && curl --fail --silent --show-error --max-time 10 https://mark13.hl.olatech.ai/version \
        | python3 -c 'import json,sys; sys.exit(json.load(sys.stdin).get("build") != sys.argv[1])' "$wanted_sha"; then
      return 0
    fi
    sleep 5
  done
  return 1
}

wait_for_auto_rollback() {
  local wanted_sha="$1" deadline=$((SECONDS + 360)) state=""
  while (( SECONDS < deadline )); do
    state="$(timeout 15 docker service inspect --format '{{.UpdateStatus.State}}' "$service")" \
      || return 1
    case "$state" in
      updating|rollback_started)
        sleep 5
        ;;
      rollback_completed)
        recovery_state_ready "$wanted_sha"
        return
        ;;
      rollback_paused|paused|completed)
        return 1
        ;;
      *)
        echo "MARK13 returned unexpected update state while waiting for rollback: $state" >&2
        return 1
        ;;
    esac
  done
  return 1
}

recovery_state_ready() {
  local wanted_sha="$1" version state
  version="$(current_version)" || return 1
  state="$(timeout 15 docker service inspect --format '{{.UpdateStatus.State}}' "$service")" \
    || return 1
  [[ "$version" =~ ^[0-9]+$ && "$version" -gt "$before_version" \
    && ( "$state" == completed || "$state" == rollback_completed ) \
    && "$(current_image)" == "$expected" \
    && "$(voice_settings)" == "$before_settings" \
    && "$(failure_action)" == "$before_failure_action" \
    && "$(core_invariants)" == "$before_invariants" \
    && "$(other_versions)" == "$before_other" \
    && "$(mark12_fingerprint)" == "$before_mark12" ]] \
    && public_ready "$wanted_sha"
}

recover_previous() {
  echo 'GPT-Live candidate failed or was not acknowledged; restoring the previous image and voice settings.' >&2
  if [[ "$before_failure_action" == rollback ]] \
    && wait_for_auto_rollback "$old_build_sha"; then
    echo 'MARK13 automatic rollback restored its previous immutable image and settings.' >&2
    return 0
  fi

  local deadline=$((SECONDS + 360)) attempts=0 update_state recovery_version recovery_image
  update_state="$(timeout 15 docker service inspect --format '{{.UpdateStatus.State}}' "$service")"
  if [[ "$update_state" == rollback_started ]]; then
    echo 'MARK13 automatic rollback is still running; refusing a competing update.' >&2
    return 1
  fi
  while (( SECONDS < deadline && attempts < 12 )); do
    attempts=$((attempts + 1))
    if recovery_state_ready "$old_build_sha"; then
      echo 'MARK13 recovered on its previous immutable image and settings.' >&2
      return 0
    fi

    recovery_version="$(current_version)" || break
    recovery_image="$(current_image)" || break
    [[ "$recovery_version" =~ ^[0-9]+$ ]] || break
    if [[ "$recovery_image" != "$candidate" && "$recovery_image" != "$expected" ]]; then
      break
    fi
    if [[ "$recovery_image" == "$expected" && "$recovery_version" -gt "$before_version" ]]; then
      update_state="$(timeout 15 docker service inspect --format '{{.UpdateStatus.State}}' "$service")" \
        || break
      if [[ "$update_state" == updating || "$update_state" == rollback_started ]]; then
        sleep 5
        continue
      fi
      # A baseline CAS can repair voice settings or FailureAction. It cannot
      # safely repair placement/resources, unrelated services, or a baseline
      # that remains publicly unhealthy after the bounded health retries.
      [[ "$(core_invariants)" == "$before_invariants" \
        && "$(other_versions)" == "$before_other" \
        && "$(mark12_fingerprint)" == "$before_mark12" ]] || break
      if [[ "$(voice_settings)" == "$before_settings" \
        && "$(failure_action)" == "$before_failure_action" ]]; then
        break
      fi
    fi

    # If the original write has not committed yet, this no-op baseline update
    # uses the same version CAS. Whichever write wins advances the version, so
    # a delayed original request cannot later install the candidate after we
    # have accepted recovery. A conflict or another uncertain response is
    # reconciled by the next read.
    if update_core "$recovery_version" "$recovery_image" "$expected" "$before_settings" "$before_failure_action"; then
      wait_ready "$old_build_sha" || true
    fi
    sleep 5
  done
  echo 'MARK13 recovery was not verified; operator inspection is required.' >&2
  return 1
}

[[ "$(current_image)" == "$expected" ]] \
  || { echo 'REFUSING: MARK13 image changed.' >&2; exit 1; }
before_version="$(current_version)"
before_other="$(other_versions)"
before_mark12="$(mark12_fingerprint)" \
  || { echo 'REFUSING: MARK12 control fingerprint is unavailable.' >&2; exit 1; }
[[ "$before_other" == *'embedder '* ]] \
  || { echo 'REFUSING: shared embedder is absent.' >&2; exit 1; }
before_settings="$(voice_settings)"
before_failure_action="$(failure_action)"
before_invariants="$(core_invariants)" \
  || { echo 'REFUSING: MARK13 lacks the approved Landlock/resource envelope.' >&2; exit 1; }

image_build_sha() {
  timeout 15 docker image inspect --format '{{json .Config.Env}}' "$1" | python3 -c '
import json,sys
values=[v.split("=",1)[1] for v in json.load(sys.stdin) if v.startswith("HL_BUILD_SHA=")]
print(values[0] if len(values)==1 else "")
'
}

timeout 180 docker pull "$expected" >/dev/null
timeout 180 docker pull "$candidate" >/dev/null
old_build_sha="$(image_build_sha "$expected")"
actual_sha="$(image_build_sha "$candidate")"
[[ "$old_build_sha" =~ ^[a-f0-9]{40}$ ]] \
  || { echo 'REFUSING: current MARK13 image lacks immutable build provenance.' >&2; exit 1; }
[[ "$actual_sha" == "$build_sha" ]] \
  || { echo 'REFUSING: candidate build SHA mismatch.' >&2; exit 1; }

# Reuse the live MARK13 database coordinates and secret without printing either.
pg_env="$(timeout 180 bash -c 'source "$1"; hl_pg_env mark13 "$2"' _ \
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
  || { echo 'REFUSING: desired DB coordinates differ from live MARK13.' >&2; exit 1; }
pw="$(timeout 30 bash -c 'source "$1"; hl_pg_password mark13' _ "$ops_root/bin/_pgenv.sh")"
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
  || { echo 'REFUSING: MARK13 Live candidate unexpectedly requires downtime.' >&2; exit 1; }
hl_candidate db-check

state="$(hl_candidate db-state)"
if (( pending == 0 )); then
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
  [[ "$schema_ok" == yes ]] \
    || { echo 'REFUSING: schema did not verify at candidate head.' >&2; exit 1; }
else
  [[ "$allow_migration" == true ]] \
    || { echo 'REFUSING: MARK13 Live candidate requires a separately authorized migration.' >&2; exit 1; }
  (( pending == 1 || pending == 2 )) \
    || { echo 'REFUSING: authorization covers only the reviewed MARK13 migration chain.' >&2; exit 1; }
  reviewed_head="$(printf '%s' "$state" | python3 -c '
import sys
rows={}
for line in sys.stdin:
    if "=" in line:
        key,value=line.rstrip("\n").split("=",1)
        if key in rows: sys.exit(1)
        rows[key]=value
pending=sys.argv[1]
head=rows.get("head")
allowed_start={
    ("a1f6c03d82be", "1"): "d10448a4e08f",
    ("a1f6c03d82be", "2"): "c8c039912f27",
    ("5b105d32509e", "1"): "a1f6c03d82be",
}.get((head, pending))
ok=(allowed_start is not None and rows.get("applied")==allowed_start
    and rows.get("pending")==pending and rows.get("downtime")=="0"
    and rows.get("ahead")=="")
print(head if ok else "no")
' "$pending")"
  [[ "$reviewed_head" != no && -n "$reviewed_head" ]] \
    || { echo 'REFUSING: MARK13 schema is not at the reviewed pre-migration revision.' >&2; exit 1; }

  [[ "$(current_image)" == "$expected" && "$(current_version)" == "$before_version" ]] \
    || { echo 'REFUSING: MARK13 changed before its database backup.' >&2; exit 1; }
  [[ "$(other_versions)" == "$before_other" && "$(mark12_fingerprint)" == "$before_mark12" ]] \
    || { echo 'REFUSING: fleet state changed before the MARK13 database backup.' >&2; exit 1; }

  # Each reviewed transition runs only on MARK13 after a restorable dump.
  # shellcheck disable=SC2086 # newline-separated KEY=VALUE pairs, deliberately split
  export $pg_env HL_PG_PASSWORD="$pw"
  backup_out="$("$ops_root/bin/db-backup.sh" mark13 "$candidate")"
  backup_path="$(printf '%s\n' "$backup_out" \
    | sed -n 's/^backed up mark13: \([^ ]*\) .*/\1/p' | tail -1)"
  [[ -n "$backup_path" && -f "$backup_path" ]] \
    || { echo 'REFUSING: MARK13 pre-migration backup was not verified.' >&2; exit 1; }
  echo "MARK13 pre-migration backup verified: $backup_path"
  echo "Migrating only MARK13 from $(printf '%s' "$state" | sed -n 's/^applied=//p') to $reviewed_head."
  hl_candidate db-upgrade
  hl_candidate db-check
  state="$(hl_candidate db-state)"
  schema_ok="$(printf '%s' "$state" | python3 -c '
import sys
rows={}
for line in sys.stdin:
    if "=" in line:
        key,value=line.rstrip("\n").split("=",1)
        if key in rows: sys.exit(1)
        rows[key]=value
ok=(rows.get("applied")==sys.argv[1]
    and rows.get("head")==sys.argv[1]
    and rows.get("pending")=="0" and rows.get("downtime")=="0"
    and rows.get("ahead")=="")
print("yes" if ok else "no")
' "$reviewed_head")"
  [[ "$schema_ok" == yes ]] \
    || { echo 'REFUSING: MARK13 migration did not reach the reviewed candidate head.' >&2; exit 1; }
fi
unset state pw HL_PG_PASSWORD

[[ "$(current_image)" == "$expected" && "$(current_version)" == "$before_version" ]] \
  || { echo 'REFUSING: MARK13 changed during migration preflight.' >&2; exit 1; }
[[ "$(other_versions)" == "$before_other" ]] \
  || { echo 'REFUSING: shared service state changed during preflight.' >&2; exit 1; }
[[ "$(mark12_fingerprint)" == "$before_mark12" ]] \
  || { echo 'REFUSING: MARK12 changed during MARK13 preflight.' >&2; exit 1; }

echo "Updating only mark13_core to GPT-Live build $build_sha"
if ! update_core "$before_version" "$expected" "$candidate" "$desired_settings" "$before_failure_action"; then
  # The Docker API is a write: transport failure does not prove that the daemon
  # rejected it. Always read back and restore the verified baseline instead of
  # leaving an unacknowledged candidate online.
  echo 'REFUSING: MARK13 update acknowledgement is uncertain.' >&2
  recover_previous || true
  exit 1
fi

candidate_verified=true
wait_ready "$build_sha" || candidate_verified=false
if [[ "$candidate_verified" == true ]] \
  && ! [[ "$(current_image)" == "$candidate" && "$(voice_settings)" == "$desired_settings" ]]; then
  echo 'MARK13 image or voice settings drifted after verification.' >&2
  candidate_verified=false
fi
if [[ "$candidate_verified" == true ]] \
  && ! [[ "$(core_invariants)" == "$before_invariants" ]]; then
  echo 'MARK13 placement or resource envelope drifted after verification.' >&2
  candidate_verified=false
fi
if [[ "$candidate_verified" == true ]] \
  && ! [[ "$(other_versions)" == "$before_other" ]]; then
  echo 'Shared service state drift detected.' >&2
  candidate_verified=false
fi
if [[ "$candidate_verified" == true ]] \
  && ! [[ "$(mark12_fingerprint)" == "$before_mark12" ]]; then
  echo 'MARK12 changed during the MARK13 rollout.' >&2
  candidate_verified=false
fi
if [[ "$candidate_verified" == true ]] \
  && ! [[ "$(failure_action)" == "$before_failure_action" ]]; then
  echo 'MARK13 update failure action drifted after verification.' >&2
  candidate_verified=false
fi
if [[ "$candidate_verified" == true ]] && ! public_ready "$build_sha"; then
  echo 'MARK13 final public health verification failed.' >&2
  candidate_verified=false
fi
if [[ "$candidate_verified" != true ]]; then
  recover_previous || true
  exit 1
fi
echo "PASS: MARK13 GPT-Live build $build_sha is ready; all other service versions are unchanged."
