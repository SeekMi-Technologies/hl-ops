# Slack onboarding pilot

Target: `slackonboardtest.stevin.app` and the Olatech Slack workspace
`T0C14QNCM43`. The owner approves the workspace install in Slack. Stevin owns
the app, client and edge settings. Retain the test org's existing database and
artifact storage opt-out.

1. Build HIDE and stevin-webui on the reviewed test branches. Record both SHA256
   image digests and the running core digest for rollback. Do not use a floating
   image tag. Check the new core's migration plan before upgrading the org.
2. Create a dedicated Stevin-managed Slack App from the Olatech pilot manifest.
   Register both HTTPS redirects, and leave token rotation disabled. The client
   pair, the core-to-edge envelope key and the resource encryption key travel
   through the existing per-org encrypted secret store. The app signing secret
   and route database password go only to the dedicated edge stack.
3. Use the scoped deployment workflow to stage
   `slack_client_id`, `slack_client_secret`, `slack_edge_key` and
   `resource_secret_key` for `slackonboardtest`. The workflow reads
   `SLACK_ONBOARDING_PILOT_SOPS` from the existing deployment environment and
   opens it inside the fleet operator. Use the fleet's age recipient to seal the
   payload. Keep the installation encryption key across restarts and reruns.
   The workflow creates only the six named pilot secrets and requires a match
   on reruns. Never use a bot token in an environment variable for this pilot.
4. Render the candidate org TOML with `core-config.py`, using the exact Slack App
   ID and the sidecar image digest. Verify the rendered core mounts the four
   org secrets and sends `/auth/*` to core. Deploy only the test org from a
   separate copy of the ops files on the fleet manager, not the shared
   checkout. Verify core and webui image digests, readiness and the existing
   email login flow. Keep the URL private until the signed route checks pass.
5. Deploy `edge-stack.yml` as `slackonboardedge` on the selected worker with its
   own secrets, isolated route database and dedicated host. Initialize that
   database with the existing `hl-edge` CLI and add only the route from
   `T0C14QNCM43` to `https://slackonboardtest.stevin.app`, referring to
   `HLEDGE_KEY_SLACKONBOARDTEST`. Verify the app signature and exact team/app
   route end-to-end. A Slack URL challenge or edge health check alone is
   insufficient. Before any installation, a valid signed event may reach core
   but cannot dispatch a turn. In the Slack application settings, point Event
   Subscriptions at the dedicated `/slack/events` endpoint and Interactivity at
   `/slack/interactions`. Keep the app uninstalled until the owner's trial.
6. Yuandong logs in to the new console, opens Integrations and chooses Add to
   Slack for Olatech. On return, confirm the workspace connection and link his
   account. Sign out and back in with Slack, comparing canonical person ID and
   owner role. Verify a real DM and channel mention with a follow-up in the
   original thread.

Rollback: revoke the route first and disable the managed installation flag.
Redeploy the previous core digest with the previous org config and no sidecar.
Retain the encrypted installation data and its key for a future pilot restart.
