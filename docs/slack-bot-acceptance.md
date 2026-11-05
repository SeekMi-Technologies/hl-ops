# Slack text bot: deployment preparation

Status: local preparation, not provisioned or deployed. Owning work: OLA-42 / HIDE #735.

The text adapter requires per-org `slack_bot_token` and `slack_edge_key` secrets.
The normal `org-secret.yml` setter accepts both; `render.py` mounts only that org's
Docker secrets, and `hl-entry.sh` exports `HL_SLACK_BOT_TOKEN` and
`HL_SLACK_EDGE_KEY` inside the process. Neither is a shared secret, a TOML value,
or a database-maintenance credential. Existing `slack_client_id` and
`slack_client_secret` remain independent OIDC credentials.

Non-secret settings are `HL_SLACK_BOT_ENABLED`, `HL_SLACK_TEAM_ID`,
`HL_SLACK_BOT_USER_ID` and `HL_SLACK_API_APP_ID`. Keep the bot disabled until its
token has passed Slack `auth.test`, all identifiers match, and its signed edge
route points to this exact instance. Enabling with missing fields fails closed
in the candidate application. This operations patch alone enables no bot and
adds no org registry entry.

## Isolated acceptance target

Prepare a new `ola42test` org on the existing fleet with its own role/database,
JWT, storage bucket and per-org secrets. Keep `image_channel = "org"` and deploy
only a reviewed, immutable candidate image containing both the admission
prerequisite and the Slack adapter. Keep WhatsApp, browser Live, phone Live and
phone verification off. Retain the normal authentication and tool approval gates.
The test account owner explicitly links Slack in Account after login; neither
the bot nor provisioning matches an account by email or creates one on ingress.

Use a dedicated edge stack and host `ola42edge.stevin.app` for this test. The
existing `connect.stevin.app` edge and SSO callback stay as deployed. The test
edge runs the existing hl-edge image, with an isolated route store and only the
approved test team route. Pin the edge and route-store images by digest and
record their source versions before deployment. Do not expose the route store
to the host or attach it to the public ingress network.

Credential destinations:

| Credential | Intended consumers |
| --- | --- |
| Slack bot token | `ola42test` HIDE core only |
| App signing secret | Dedicated test edge only |
| Random instance envelope key | Test edge and `ola42test` core |
| Route-store password | Test edge and its dedicated database only |
| Slack OIDC client | `ola42test` login/account-linking only |

The edge keeps no bot token. Its route names the environment variable holding
the envelope key; the key value never enters the route row. Use hl-edge's
existing `db-init`, `add-route` and `set-status` CLI. Route creation is a separate
operator action, never a startup action that could reactivate a revoked route.
Secrets travel through the approved secret store and Docker secret mounts;
do not put them in command arguments, action inputs, logs or this document.

## Ordered execution and gates

1. After owner push authorization, publish the reviewed adapter feature branch
   and this operations patch; open the operations draft PR. Run HIDE's manual
   build on the feature ref: it runs all Linux gates and creates an image without
   an org deployment dispatch. An `org/*` ref would dispatch, so do not use that
   lane to obtain a build only. Keep the adapter PR separate from the prerequisite:
   open it against main once the prerequisite has received its own merge approval.
2. Record the exact code SHA and image digest; complete the test edge stack and
   scoped operator packet against those images. Review the resource list,
   capacity, credential destinations, entry URL and rollback before deployment.
3. With deployment authorization, provision only the new test org. The standard
   provision path also invokes shared-secret materialization, disk pruning and
   shared-embedder ensure. Inspect these effects and fleet capacity first; do not
   describe the canonical command as exclusively creating per-org resources.
4. Verify the running image digest and `/version`, readiness, auth and private
   per-org resources. Verify `auth.test` team/bot identity without retaining its
   token. Mount the bot credentials and matching instance key.
5. Deploy the isolated edge and route store, create the one approved team route,
   and verify a signed probe traverses the real edge to the candidate instance.
   An unsigned request must fail; a health response alone proves no event route.
6. Set the app's Request URL to the verified test host's `/slack/events`, then
   confirm Slack's URL challenge. Subscribe to `app_mention`, `message.im`,
   `tokens_revoked` and `app_uninstalled`. Interactions remain off for S1+S2.
7. The owner links their identity, then runs the real DM, channel mention,
   same-thread follow-up, unlinked refusal and two-person isolation cases.
   Correlate visible Slack receipts with event/turn/trace IDs and the build.
8. Cross-channel send and controlled outbox replay need the explicitly selected
   test Feishu surface and channel. Foreground confirmations must cancel safely;
   F1-dependent background/board approval is not a passing acceptance criterion.

## Rollback and limits

Pause ingress by disabling the test app's event subscription and revoking the
test route. Disable the bot on the test core. Do not uninstall the app or revoke
its existing OIDC token as a shortcut: the same app still provides Slack login.
Keep test data until evidence is saved; deleting the org, databases, bucket or
secrets requires the separately confirmed retirement scope.

This packet is preparation, not an installation, deployment, routing or real
Slack-message receipt. It does not authorize merging the prerequisite or either
new PR. Full live acceptance cannot be inferred from green tests or image builds.
