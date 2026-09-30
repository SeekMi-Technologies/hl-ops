#!/usr/bin/env bash
# hl-guard.sh — manager-node resource guard for the Hidden Layer fleet.
#
# Installed on the swarm manager (ola-box-6) as a root cron every 5 minutes:
#
#   */5 * * * * root /usr/local/sbin/hl-guard.sh
#
# DETECT, NEVER REMEDIATE. It watches three signals and, when one crosses its
# threshold, POSTs a JSON alert to a Devin Automation webhook (`webhook:incoming`
# trigger, `ola-box-6 resource guard`); the spawned Devin session does the
# announcing (Ola API → 「OLA DevOps」group), diagnosis over SSH, ladder
# remediation, and the result report. Keeping every mutating call in the session
# means the escalation ladder is reviewed code in a prompt, not a cron's idea of
# a good time to restart postgres at 4am.
#
# Signals and thresholds (all overridable in /etc/hl-guard.env):
#   memory   MemAvailable < MEM_AVAIL_MIN_MB (300) — the box is 1.87 GiB and has
#            kernel-OOM'd the embedder before; fire early, not at the cliff.
#   disk     / usage >= DISK_USE_MAX_PCT (80). Docker images accumulate here;
#            ~10 GiB was reclaimable at install time.
#   service  any `docker service ls` task with seen < desired replicas for
#            SERVICE_CONFIRM (2) consecutive runs — one tick of grace so a
#            rolling deploy does not page.
# Cooldown: each kind refires at most every COOLDOWN_S (7200) while still
# breached — state files under /var/lib/hl-guard (or $HL_GUARD_STATE_DIR).
#
# Config: /etc/hl-guard.env (root 600) holds HL_GUARD_WEBHOOK_URL and
# HL_GUARD_WEBHOOK_SECRET (X-Webhook-Secret) — see bin/hl-guard.env.example.
# It is a live credential: NEVER committed here, same rule as secrets.enc.
# With no env file the script exits 0 silently — install order does not matter.
set -u
umask 077

ENV_FILE="${HL_GUARD_ENV_FILE:-/etc/hl-guard.env}"
STATE_DIR="${HL_GUARD_STATE_DIR:-/var/lib/hl-guard}"
LOG="${HL_GUARD_LOG:-/var/log/hl-guard.log}"
MEMINFO_FILE="${HL_GUARD_MEMINFO:-/proc/meminfo}"
MEM_AVAIL_MIN_MB=300
DISK_USE_MAX_PCT=80
COOLDOWN_S=7200
SERVICE_CONFIRM=2

[ -r "$ENV_FILE" ] && . "$ENV_FILE"
[ -n "${HL_GUARD_WEBHOOK_URL:-}" ] || exit 0
mkdir -p "$STATE_DIR"

now=$(date +%s)
mem_total_kb=$(awk '/^MemTotal:/{print $2}' "$MEMINFO_FILE")
mem_avail_kb=$(awk '/^MemAvailable:/{print $2}' "$MEMINFO_FILE")
mem_total_mb=$(( mem_total_kb / 1024 ))
mem_avail_mb=$(( mem_avail_kb / 1024 ))
mem_avail_pct=$(( mem_avail_kb * 100 / mem_total_kb ))
disk_pct=$(df -P / | awk 'NR==2{gsub(/%/,"",$5); print $5}')

kinds=""

if [ "$mem_avail_mb" -lt "$MEM_AVAIL_MIN_MB" ]; then
  kinds="memory"
fi
if [ "$disk_pct" -ge "$DISK_USE_MAX_PCT" ]; then
  kinds="${kinds:+$kinds,}disk"
fi

# Services below desired replicas (e.g. "steve_core=0/1"); the counter file is
# what makes "two consecutive checks" survive across cron invocations.
bad_svcs=$(docker service ls --format '{{.Name}} {{.Replicas}}' 2>/dev/null \
  | awk '{split($2,a,"/"); if(a[1]+0<a[2]+0) print $1"="$2}' | paste -sd',' -)
count_file="$STATE_DIR/service_bad_count"
if [ -n "$bad_svcs" ]; then
  prev=0; [ -f "$count_file" ] && prev=$(cat "$count_file")
  echo $(( prev + 1 )) > "$count_file"
  if [ "$prev" -ge $(( SERVICE_CONFIRM - 1 )) ]; then
    kinds="${kinds:+$kinds,}service"
  fi
else
  rm -f "$count_file"
fi

[ -z "$kinds" ] && exit 0

# Cooldown per kind — a sustained breach refires at most every COOLDOWN_S.
fire=""
IFS=',' read -ra ks <<< "$kinds"
for k in "${ks[@]}"; do
  last=0; [ -f "$STATE_DIR/last_$k" ] && last=$(cat "$STATE_DIR/last_$k")
  if [ $(( now - last )) -ge "$COOLDOWN_S" ]; then
    fire="${fire:+$fire,}$k"
    echo "$now" > "$STATE_DIR/last_$k"
  fi
done
[ -z "$fire" ] && exit 0

# Context snapshot for the session prompt — sanitized to keep the JSON valid.
top_procs=$(ps -eo comm,%mem,rss --sort=-rss | head -9 | tail -8 \
  | awk '{printf "%s(%s%%,%dMi) ",$1,$2,int($3/1024)}' | tr -d '"\\')
top_ctrs=$(docker stats --no-stream --format '{{.Name}} {{.MemUsage}}' 2>/dev/null \
  | sort -t' ' -k2 -rh | head -8 | paste -sd'; ' - | tr -d '"\\')
bad_svcs=$(printf '%s' "$bad_svcs" | tr -d '"\\')

payload=$(printf '{"source":"hl-guard","host":"ola-box-6","kind":"%s","ts":%s,"mem_total_mb":%s,"mem_available_mb":%s,"mem_available_pct":%s,"disk_root_pct":%s,"bad_services":"%s","top_processes":"%s","top_containers":"%s"}' \
  "$fire" "$now" "$mem_total_mb" "$mem_avail_mb" "$mem_avail_pct" "$disk_pct" \
  "$bad_svcs" "$top_procs" "$top_ctrs")

echo "$(date -Is) fire=$fire mem_avail=${mem_avail_mb}Mi(${mem_avail_pct}%) disk=${disk_pct}% bad=${bad_svcs:-none}" >> "$LOG"
if ! curl -fsS -m 15 -X POST "$HL_GUARD_WEBHOOK_URL" \
      -H 'Content-Type: application/json' \
      -H "X-Webhook-Secret: ${HL_GUARD_WEBHOOK_SECRET:-}" \
      -d "$payload" >> "$LOG" 2>&1; then
  echo "$(date -Is) webhook POST failed" >> "$LOG"
fi
