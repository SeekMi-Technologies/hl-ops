#!/usr/bin/env bash
# Ensure the shared embedding sidecar exists before org stacks point at it.
# The org stacks attach to the external hl-data overlay and use http://embedder:8100/v1.
#
#   embedder.sh <image_tag> [--recreate]
#
# ONE PER SHARED-SERVICES NODE, NOT ONE ON THE MANAGER. This used to be a single replica
# pinned to `node.hostname==$(hostname)` — the manager, because that is where ops runs. The
# manager is 1.87 GiB and also carries traefik, fleetbot, shared-postgres and the plain-compose
# devboards, and swarm's scheduler cannot see the last two at all. On 2026-09-01 the node
# global-OOM'd and the kernel killed the embedder (`constraint=CONSTRAINT_NONE ... global_oom
# ... anon-rss:636440kB`) while its own 1200M cgroup limit was nowhere near — the node ran out,
# and the kernel picks the largest RSS, which is always this process.
#
# So placement is now a LABEL, `embedder=true`, on the small non-landlock boxes that org cores
# are kept off (base.toml [fleet].core_node_labels), and the mode is `global`: exactly one task
# per labelled node, no "did it actually spread?" question, and labelling a future box adds a
# replica for free. That plurality is also what makes a roll survivable — see UPDATE POLICY.
#
# THE HOST PUBLISH IS GONE. `--publish published=8100,mode=host` was the reason this had to be a
# single pinned replica, and nothing used it: consumers reach the service by overlay DNS
# (base.toml HL_EMBEDDING_BASE_URL = http://embedder:8100/v1) and the healthcheck's
# localhost:8100 runs INSIDE the container. `grep -rn 8100` across both repos finds no other user.
set -euo pipefail
IMAGE_TAG="${1:?usage: embedder.sh <image_tag> [--recreate]}"
RECREATE=""
[ "${2:-}" = "--recreate" ] && RECREATE=1

MODEL="${HL_EMBEDDING_MODEL:-sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2}"
SERVICE="${HL_EMBEDDER_SERVICE:-embedder}"
CACHE_VOLUME="${HL_EMBEDDER_CACHE_VOLUME:-hl_embedder_cache}"
NODE_LABEL="${HL_EMBEDDER_NODE_LABEL:-embedder=true}"
# The cgroup cap. Measured 2026-09-12: 621 MiB anon steady, 701 peak across a model load. It was
# 1200M, which on a 1.87 GiB shared-services box lets this one process take the node down with
# it; 900M still clears the load spike by ~200 MiB.
MEMORY_LIMIT="${HL_EMBEDDER_MEMORY_LIMIT:-900M}"
# Swarm's scheduler bin-packs on RESERVATIONS ONLY — it never looks at real usage. This service
# keeps ~640MB resident (fastembed model + load spike) but used to advertise `Reservations={}`,
# so the node running it looked like the emptiest in the fleet and won new org cores. That is
# what put a core next to the embedder on the 1.83Gi manager and global-OOM'd the node (#24).
MEMORY_RESERVE="${HL_EMBEDDER_MEMORY_RESERVE:-700M}"
CONSTRAINT="node.labels.${NODE_LABEL/=/==}"
HEALTH_CMD="python -c \"import urllib.request; urllib.request.urlopen(\\\"http://localhost:8100/health\\\")\""

# UPDATE POLICY: stop-first, one node at a time. Deliberately NOT start-first, which is what the
# org cores use — start-first would need the 700M reservation TWICE on one shared-services box,
# and 2*700 does not fit in 1.87 GiB beside the ola-gateway stack or the OS, so the new task
# would simply never schedule. Availability here comes from there being another replica on
# another node, not from overlapping tasks on one: with parallelism 1 only ever one node's
# embedder is down, and swarm drops a stopped task from the overlay VIP so callers land on the
# healthy one. `--update-delay` holds between nodes so the model is loaded and serving before
# the next node's task is touched.
UPDATE_ARGS=(--update-order stop-first --update-parallelism 1 --update-delay 30s
             --update-failure-action pause)

if ! docker network inspect hl-data >/dev/null 2>&1; then
  docker network create -d overlay --attachable hl-data >/dev/null
fi

# Fail closed on an unlabelled fleet. A `global` service whose constraint matches no node is not
# an error to swarm — it converges happily to ZERO tasks and every org core loses its embedder
# with nothing in `docker service ls` looking wrong (it prints 0/0, not 0/1).
#
# A FUNCTION, called only right before this script would create, remove or reshape the service —
# not at the top. Every org deploy runs this script, and during the migration window the service
# is still the old replicated one while no node is labelled yet; a top-level check would fail
# every org's deploy (`set -e` in deploy.sh) on a path that was only ever going to print a
# warning and leave the service alone.
require_labelled_nodes() {
  if [ -z "$(docker node ls --filter "node.label=${NODE_LABEL}" --format '{{.Hostname}}')" ]; then
    echo "no swarm node carries the label ${NODE_LABEL}; a global service would run ZERO tasks." >&2
    echo "label the shared-services boxes first, e.g." >&2
    echo "  docker node update --label-add ${NODE_LABEL} box3" >&2
    echo "  docker node update --label-add ${NODE_LABEL} iZrj90f9nb3lghbl578i61Z" >&2
    exit 1
  fi
}

# Everything this script manages, hashed into one service label. The old script called
# `docker service update` UNCONDITIONALLY, and bin/deploy.sh called the script on every org
# deploy passing that org's own image tag — so the fleet-wide sidecar was re-imaged, and
# stop-first rolled, several times a day (4 clean `exit=0 msg=shutdown` rolls on 2026-09-03
# alone). deploy.sh now passes the pinned [fleet].embedder_image, and this fingerprint makes the
# no-change case a genuine no-op rather than a roll that happens to land on the same image.
SPEC="$(printf '%s\n' "$IMAGE_TAG" "$MODEL" "$MEMORY_LIMIT" "$MEMORY_RESERVE" "$CONSTRAINT" \
        "global" "${UPDATE_ARGS[*]}" "$HEALTH_CMD" | sha256sum | cut -c1-16)"

if ! docker service inspect "$SERVICE" >/dev/null 2>&1; then
  require_labelled_nodes
  echo "creating $SERVICE @ $IMAGE_TAG (global, $CONSTRAINT)"
  docker service create \
    --with-registry-auth \
    --name "$SERVICE" \
    --mode global \
    --constraint "$CONSTRAINT" \
    --network hl-data \
    --env "HL_EMBEDDING_MODEL=$MODEL" \
    --mount "type=volume,source=$CACHE_VOLUME,target=/cache" \
    --limit-memory "$MEMORY_LIMIT" \
    --reserve-memory "$MEMORY_RESERVE" \
    --restart-condition any \
    --label "hl.embedder.spec=$SPEC" \
    "${UPDATE_ARGS[@]}" \
    --health-cmd "$HEALTH_CMD" \
    --health-interval 5s \
    --health-timeout 5s \
    --health-retries 120 \
    --health-start-period 10m \
    --entrypoint uvicorn \
    "$IMAGE_TAG" hidden_layer.memory.embedder_server:app --host 0.0.0.0 --port 8100
  exit 0
fi

# `docker service update` cannot change a service's mode, so the replicated->global migration is
# a remove + create: a real (short) outage, and the first task on each newly labelled node
# downloads the 235 MB model into that node's own cache volume — leave that volume EMPTY; a
# copied partial cache crash-loops the task (see README, "Shared embedder"). That is an operator's
# call to make in a quiet window, NOT something to do in the middle of somebody's org deploy —
# so the default is to say so and leave the running service alone, keeping CD green.
MODE="$(docker service inspect "$SERVICE" --format '{{if .Spec.Mode.Global}}global{{else}}replicated{{end}}')"
if [ "$MODE" != "global" ]; then
  if [ -z "$RECREATE" ]; then
    echo "WARNING: $SERVICE is '$MODE'; it must be recreated as 'global' to run one task per" >&2
    echo "         ${NODE_LABEL} node. Leaving it as-is. When you have a quiet window, run:" >&2
    echo "           bin/embedder.sh $IMAGE_TAG --recreate" >&2
    exit 0
  fi
  # BEFORE the rm: removing the working replicated service and then discovering there is nowhere
  # to put the global one would turn a planned short outage into an open-ended one.
  require_labelled_nodes
  echo "recreating $SERVICE as global (was $MODE)"
  docker service rm "$SERVICE"
  exec "$0" "$IMAGE_TAG"
fi

if [ "$(docker service inspect "$SERVICE" --format '{{index .Spec.Labels "hl.embedder.spec"}}')" = "$SPEC" ]; then
  echo "$SERVICE up to date @ $IMAGE_TAG"
  exit 0
fi

require_labelled_nodes
echo "ensuring $SERVICE @ $IMAGE_TAG"
# Converge placement rather than assume it: drop whatever constraints are on the service now and
# re-add the one we want. `--constraint-rm` matches by exact string, so naming only "$CONSTRAINT"
# would silently leave a stale one (the old node.hostname pin, or a previous NODE_LABEL) ANDed
# alongside the new one — two constraints that both must hold, which is how a service ends up
# scheduling nowhere.
CONSTRAINT_ARGS=()
while read -r c; do
  [ -n "$c" ] && CONSTRAINT_ARGS+=(--constraint-rm "$c")
done < <(docker service inspect "$SERVICE" \
           --format '{{range .Spec.TaskTemplate.Placement.Constraints}}{{println .}}{{end}}')
CONSTRAINT_ARGS+=(--constraint-add "$CONSTRAINT")

# Same for the legacy host publish: --publish-rm on a port that is not published is fine, but
# only ask when there is something to remove so the no-op case stays a genuine no-op.
PUBLISH_ARGS=()
if docker service inspect "$SERVICE" --format '{{json .Endpoint.Ports}}' | grep -q 8100; then
  PUBLISH_ARGS+=(--publish-rm 8100)
fi

docker service update --detach=false \
  --with-registry-auth \
  --image "$IMAGE_TAG" \
  "${CONSTRAINT_ARGS[@]}" \
  "${PUBLISH_ARGS[@]}" \
  --env-add "HL_EMBEDDING_MODEL=$MODEL" \
  --limit-memory "$MEMORY_LIMIT" \
  --reserve-memory "$MEMORY_RESERVE" \
  --label-add "hl.embedder.spec=$SPEC" \
  "${UPDATE_ARGS[@]}" \
  --health-cmd "$HEALTH_CMD" \
  --health-interval 5s \
  --health-timeout 5s \
  --health-retries 120 \
  --health-start-period 10m \
  "$SERVICE"

# No external smoke here on purpose: create/update above run attached, and swarm only
# converges once the container health-cmd (same /health probe, correct netns) passes.
# A host-side `curl localhost:8100` breaks the bot lane, which runs this script inside
# a container without host networking (issue #6) — and there is no published port to curl.
