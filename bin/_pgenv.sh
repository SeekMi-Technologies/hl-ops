#!/usr/bin/env bash
# Sourced helper: where ONE org's database lives, and what can talk to it.
#
# Not a script — `source` it. Exists because five callers now need the same three
# answers and deploy.sh's own comment warned what a second copy would cost:
# render.py owns the HL_PG_* defaults (dbname hl_<org>, user <org>, host
# shared-postgres-pgvector), and an org that overrides one would silently be
# dumped, restored, or surveyed against the WRONG database by whichever copy of
# the logic drifted first. So the connection details keep coming out of the
# rendered spec, and every caller reads them from here.
#
#   hl_pg_env_from_spec <spec-json>   -> HL_PG_* KEY=VALUE lines (deploy.sh already
#                                        rendered the spec; don't render it twice)
#   hl_pg_env <org> [image_tag]       -> same, rendering first; resolves the org's
#                                        CURRENTLY RUNNING image when none is given
#   hl_pg_env_batch <image> <org...>  -> the same for MANY orgs in ONE container
#   hl_pg_password <org>              -> the org role's password from sops
#   hl_pg_client_image                -> an image whose pg_dump/pg_restore can talk
#                                        to the shared server
#   hl_image_ref <service image>      -> that reference, runnable by `docker run`

# .enc has no sops-recognized extension, so sops would default to JSON and choke on the
# leading `#` comment. Pin the dotenv store for every decrypt (same as provision.sh).
HL_SOPS_DEC="sops --decrypt --input-type dotenv --output-type dotenv"

hl_image_ref() {
  # A swarm service image can be `repo:tag`, `repo:tag@sha256:...`, or `repo@sha256:...`
  # with NO tag — the last is what a deploy that resolved a digest leaves behind
  # (mark12_core is pinned that way today).
  #
  # Dropping everything from `@` is right for the middle form and WRONG for the last: it
  # leaves a bare repository, which docker then resolves to `:latest` — an image this
  # fleet never publishes. The symptom is an "unauthorized"/"not found" pull for an image
  # that is sitting right there under its digest.
  local ref="${1:?hl_image_ref: <image>}" stripped="${1%%@*}"
  if [[ "${stripped##*/}" == *:* ]]; then printf '%s' "$stripped"; else printf '%s' "$ref"; fi
}

hl_pg_env_from_spec() {
  # The box's python3 is 3.6 — too old for tomllib (which is why render.py runs inside
  # the image), but plenty for json.
  printf '%s' "$1" | python3 -c '
import json, sys
env = json.load(sys.stdin)["services"]["core"]["environment"]
for key in ("HL_PG_HOST", "HL_PG_PORT", "HL_PG_DBNAME", "HL_PG_USER"):
    print("%s=%s" % (key, env[key]))
'
}

hl_pg_env() {
  local org="${1:?hl_pg_env: <org>}" image="${2:-}"
  if [[ -z "$image" ]]; then
    # Same resolution the deploy workflow does for a config-only push: whatever this
    # org runs right now. Reading the org's database does not deserve a fleet image
    # bump, and a backup taken with a NEWER image would render a spec for a shape the
    # org has not been migrated to yet.
    image="$(docker service inspect --format '{{ (index .Spec.TaskTemplate.ContainerSpec.Image) }}' \
             "${org}_core" 2>/dev/null)"
    [[ -n "$image" ]] || { echo "no ${org}_core service — pass an image tag explicitly" >&2; return 1; }
    image="$(hl_image_ref "$image")"
  fi
  local here spec
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  # cd so the compose's relative `./bin/hl-entry.sh` config path resolves on the HOST,
  # and mount hl-ops read-only at /ops for base.toml + orgs/<org>/config.toml.
  spec="$(cd "$here" && docker run --rm -v "$here":/ops:ro -w /ops \
          --entrypoint python3 "$image" bin/render.py "$org" "$image")" || return 1
  hl_pg_env_from_spec "$spec"
}

hl_pg_env_batch() {
  # One container, N renders inside it — instead of N containers.
  #
  # The image contributes nothing here but a Python 3.11+ to run bin/render.py with (the
  # box's own python3 is 3.6, too old for tomllib); the script and the config both come
  # from the mounted /ops. So the per-org container start was pure overhead: a cold start
  # of this image on the manager is ~30s, which is most of what made a fleet-wide survey
  # take half an hour. The loop lives in bin/_render_pg_env.py, which runs in there.
  #
  # Output is blocked per org (`#org=<slug>`, then its HL_PG_* lines, or `#error=<slug>`),
  # so a caller can tell whose values are whose and one broken config cannot cost the
  # other orgs their answers.
  local image="${1:?hl_pg_env_batch: <image> <org...>}"; shift
  local here
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  (cd "$here" && docker run --rm -v "$here":/ops:ro -w /ops \
     --entrypoint python3 "$image" bin/_render_pg_env.py "$image" "$@")
}


hl_pg_password() {
  local org="${1:?hl_pg_password: <org>}" here pw
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  pw="$($HL_SOPS_DEC "$here/orgs/$org/secrets.enc" | sed -n 's/^pg_password=//p')"
  [[ -n "$pw" ]] || { echo "pg_password missing from orgs/$org/secrets.enc" >&2; return 1; }
  printf '%s' "$pw"
}

hl_pg_client_image() {
  # The SERVER'S OWN image, so pg_dump can never be older than the server it dumps
  # (libpq refuses a newer server than the client for dumps, and the fleet's postgres
  # gets bumped by a different hand than this repo). No hardcoded tag to drift.
  local image
  image="$(docker service inspect --format '{{ (index .Spec.TaskTemplate.ContainerSpec.Image) }}' \
           shared-postgres-pgvector 2>/dev/null)"
  [[ -z "$image" ]] || image="$(hl_image_ref "$image")"
  if [[ -z "$image" ]]; then
    # Not a swarm service on some boxes (it predates the stack files). Fall back to the
    # image the fleet actually runs; override with HL_PG_CLIENT_IMAGE if that changes.
    image="${HL_PG_CLIENT_IMAGE:-pgvector/pgvector:pg16}"
  fi
  printf '%s' "$image"
}
