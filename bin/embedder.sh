#!/usr/bin/env bash
# Ensure the shared embedding sidecar exists before org stacks point at it.
# The org stacks attach to the external hl-data overlay and use http://embedder:8100/v1.
set -euo pipefail
IMAGE_TAG="${1:?usage: embedder.sh <image_tag>}"
MODEL="${HL_EMBEDDING_MODEL:-sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2}"
NODE_HOSTNAME="${HL_EMBEDDER_NODE_HOSTNAME:-$(hostname)}"
SERVICE="${HL_EMBEDDER_SERVICE:-embedder}"
CACHE_VOLUME="${HL_EMBEDDER_CACHE_VOLUME:-hl_embedder_cache}"
MEMORY_LIMIT="${HL_EMBEDDER_MEMORY_LIMIT:-1200M}"
# Swarm's scheduler bin-packs on RESERVATIONS ONLY — it never looks at real usage. This service
# keeps ~600MB resident (fastembed model + load spike) but used to advertise `Reservations={}`,
# so the node running it looked like the emptiest in the fleet and won new org cores. That is
# what put a core next to the embedder on the 1.83Gi manager and global-OOM'd the node (#24).
MEMORY_RESERVE="${HL_EMBEDDER_MEMORY_RESERVE:-700M}"
HEALTH_CMD="python -c \"import urllib.request; urllib.request.urlopen(\\\"http://localhost:8100/health\\\")\""

if ! docker network inspect hl-data >/dev/null 2>&1; then
  docker network create -d overlay --attachable hl-data >/dev/null
fi

if docker service inspect "$SERVICE" >/dev/null 2>&1; then
  echo "ensuring $SERVICE @ $IMAGE_TAG"
  docker service update --detach=false \
    --with-registry-auth \
    --image "$IMAGE_TAG" \
    --env-add "HL_EMBEDDING_MODEL=$MODEL" \
    --limit-memory "$MEMORY_LIMIT" \
    --reserve-memory "$MEMORY_RESERVE" \
    --health-cmd "$HEALTH_CMD" \
    --health-interval 5s \
    --health-timeout 5s \
    --health-retries 120 \
    --health-start-period 10m \
    "$SERVICE"
else
  echo "creating $SERVICE @ $IMAGE_TAG on $NODE_HOSTNAME"
  docker service create \
    --with-registry-auth \
    --name "$SERVICE" \
    --constraint "node.hostname==$NODE_HOSTNAME" \
    --network hl-data \
    --publish published=8100,target=8100,mode=host \
    --env "HL_EMBEDDING_MODEL=$MODEL" \
    --mount "type=volume,source=$CACHE_VOLUME,target=/cache" \
    --limit-memory "$MEMORY_LIMIT" \
    --reserve-memory "$MEMORY_RESERVE" \
    --restart-condition any \
    --health-cmd "$HEALTH_CMD" \
    --health-interval 5s \
    --health-timeout 5s \
    --health-retries 120 \
    --health-start-period 10m \
    --entrypoint uvicorn \
    "$IMAGE_TAG" hidden_layer.memory.embedder_server:app --host 0.0.0.0 --port 8100
fi

# No external smoke here on purpose: create/update above run attached, and swarm only
# converges once the container health-cmd (same /health probe, correct netns) passes.
# A host-side `curl localhost:8100` breaks the bot lane, which runs this script inside
# a container without host networking (issue #6).
