#!/usr/bin/env bash
# Run packaged memory-history audit/migration modules as a one-shot Swarm service.
# Audit and dry-run are read-only. Mutating modes require an exact confirmation phrase
# and are still subject to the GitHub production-environment gate.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ORG="${1:?usage: memory-scope.sh <org> <audit|dry-run|apply|rollback> [confirmation] [run-id]}"
MODE="${2:?usage: memory-scope.sh <org> <audit|dry-run|apply|rollback> [confirmation] [run-id]}"
CONFIRMATION="${3:-}"
RUN_ID="${4:-$(date +%s)}"

[[ "$ORG" =~ ^[a-z0-9_]+$ ]] || { echo "invalid org '$ORG'" >&2; exit 2; }
[[ "$RUN_ID" =~ ^[0-9]+$ ]] || { echo "run-id must be numeric" >&2; exit 2; }
case "$MODE" in
  audit|dry-run) ;;
  apply)
    [[ "$CONFIRMATION" == "APPLY $ORG" ]] || {
      echo "apply requires confirmation: APPLY $ORG" >&2; exit 2;
    }
    ;;
  rollback)
    [[ "$CONFIRMATION" == "ROLLBACK $ORG" ]] || {
      echo "rollback requires confirmation: ROLLBACK $ORG" >&2; exit 2;
    }
    ;;
  *) echo "mode must be audit, dry-run, apply, or rollback" >&2; exit 2 ;;
esac
[[ -f "$HERE/orgs/$ORG/config.toml" ]] || { echo "unknown org '$ORG'" >&2; exit 2; }

CORE_SERVICE="${ORG}_core"
IMAGE_TAG="$(docker service inspect --format \
  '{{ (index .Spec.TaskTemplate.ContainerSpec.Image) }}' "$CORE_SERVICE" 2>/dev/null \
  | sed 's/@.*//')"
[[ -n "$IMAGE_TAG" ]] || { echo "org '$ORG' has no running core service" >&2; exit 1; }

STACK="hl-maintenance-${ORG}-memory-${RUN_ID}"
SERVICE="${STACK}_memory_scope"
cleanup() {
  docker stack rm "$STACK" >/dev/null 2>&1 || true
}
trap cleanup EXIT

PRESENT_SECRETS="$(docker secret ls --format '{{.Name}}' | paste -sd, -)"
cd "$HERE"
echo "memory-scope: org=$ORG mode=$MODE image=${IMAGE_TAG##*:} stack=$STACK"
docker run --rm -e HL_PRESENT_SECRETS="$PRESENT_SECRETS" \
  -v "$HERE":/ops:ro -w /ops --entrypoint python3 "$IMAGE_TAG" \
  bin/render_memory_scope.py "$ORG" "$IMAGE_TAG" "$MODE" \
  | docker stack deploy --with-registry-auth -c - "$STACK"

for _ in $(seq 1 120); do
  state="$(docker service ps --no-trunc --format '{{.CurrentState}}' "$SERVICE" 2>/dev/null \
    | head -1 || true)"
  case "$state" in
    Complete*)
      docker service logs --raw "$SERVICE"
      echo "memory-scope: completed"
      exit 0
      ;;
    Failed*|Rejected*)
      docker service logs --raw "$SERVICE" 2>&1 || true
      error="$(docker service ps --no-trunc --format '{{.Error}}' "$SERVICE" 2>/dev/null \
        | head -1 || true)"
      echo "memory-scope: failed: ${error:-$state}" >&2
      exit 1
      ;;
  esac
  sleep 2
done

docker service logs --raw "$SERVICE" 2>&1 || true
echo "memory-scope: timed out waiting for one-shot task" >&2
exit 1
