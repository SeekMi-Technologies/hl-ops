#!/usr/bin/env bash
# Roll the fleet onto base.toml's current [fleet].webui_image — the fan-out half of
# .github/workflows/webui-release.yml, run on the swarm manager after that workflow has
# committed the new tag.
#
# Each org is redeployed with bin/deploy.sh at its CURRENT running core image (digest kept,
# exactly as deploy.yml's config-push path does), so core is untouched — swarm only rolls the
# services whose spec changed, i.e. the webui sidecar — and what runs always equals what git
# renders. deploy.sh also owns the core-version gate for the fleet-default webui and smoke-tests
# /__webui/health, so a broken build fails here instead of quietly serving.
#
# Canary order: sandbox, then acme, then everyone else alphabetically. The first failing org
# stops the rollout (swarm's start-first rollback has already restored that org's sidecar);
# orgs after it stay on the previous webui until the next release or a manual re-run.
#
# No fleet lock here on purpose: each deploy.sh takes it for its own org, so a long fan-out
# never blocks a bot op or a core deploy for more than one org's roll.
#
#   webui-rollout.sh                 # every provisioned org
#   webui-rollout.sh sandbox acme    # just these
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$HERE"

if (( $# )); then
  orgs=("$@")
else
  mapfile -t rest < <(find orgs -mindepth 1 -maxdepth 1 -type d -printf '%f\n' \
                        | grep -vxE 'sandbox|acme' | sort)
  orgs=()
  for o in sandbox acme "${rest[@]}"; do [[ -d "orgs/$o" ]] && orgs+=("$o"); done
fi

updated=() skipped=() failed=""
for org in "${orgs[@]}"; do
  # An explicit opt-out never needs a webui roll.
  if grep -qE '^[[:space:]]*webui[[:space:]]*=[[:space:]]*false' "orgs/$org/config.toml" 2>/dev/null; then
    skipped+=("$org(opted-out)"); continue
  fi
  image="$(docker service inspect --format '{{ (index .Spec.TaskTemplate.ContainerSpec.Image) }}' \
             "${org}_core" 2>/dev/null || true)"
  if [[ -z "$image" ]]; then
    skipped+=("$org(not-provisioned)"); continue
  fi
  echo "::group::webui rollout: $org @ $image"
  if "$HERE/bin/deploy.sh" "$org" "$image"; then
    echo "::endgroup::"
    if docker service inspect "${org}_webui" >/dev/null 2>&1; then
      updated+=("$org")
    else
      skipped+=("$org(core-too-old)")
    fi
  else
    echo "::endgroup::"
    failed="$org"
    break
  fi
done

echo "webui rollout summary"
echo "  updated: ${updated[*]:-none}"
echo "  skipped: ${skipped[*]:-none}"
if [[ -n "$failed" ]]; then
  echo "  FAILED:  $failed — rollout stopped; later orgs were not touched" >&2
  exit 1
fi
