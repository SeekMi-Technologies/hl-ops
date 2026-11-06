# Slack text bot: deployment preparation

Status: isolated core, dedicated edge and private route database deployed and
transport-verified. After explicit owner confirmation, Slack Event Subscriptions
are On and the Request URL is Verified by Slack's real challenge. The four saved
events are app_mention, message.im, tokens_revoked and app_uninstalled. Existing
OAuth scopes, SSO callback and other app features were read back unchanged.
Owner login/account binding, DM continuation, channel mention and original-thread
continuation have real UI/trace receipts. A new channel root uses its own short-term
session. Second-account admission/isolation remains deferred by the owner.
Core duplicate replay and the controlled two-message outbox replay have now passed
with live operator/UI receipts. Approval coverage is tracked per request; readiness
or a model refusal is not a passing cancellation result. The replacement case
below reaches the cancel_automation SDK gate without selecting a real resource.
Owning work: OLA-42 / HIDE #735.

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

Deployment and transport receipts are recorded below. They are not real Slack
message or identity-binding acceptance receipts. No prerequisite or implementation
PR has been merged as part of this isolated deployment.

## Concrete operator packet (2026-11-05)

The dedicated implementation is `services/slack-acceptance/` with the guarded
`.github/scripts/slack-acceptance.py` operator. Dispatch the existing
`manager-diagnostics.yml` on `test/ola42-slack-acceptance`, specifying
`slack_operation` and always `recording_operation=none, prune_unused_images=false`.
The unchanged ordinary diagnostics job is excluded during Slack operations.
No workflow commits or pushes to main, and the shared checkout is never rsynced.

Pinned images (registry manifests resolved independently):

| Consumer | Immutable index digest | Source |
| --- | --- | --- |
| Core | `a669ea4e2ff7112923499caed185b0f1fe720f3a00ada83fc80ec1c4ee36d081` | HIDE `317c9218e109542f678bce4887df9efb620c9268` |
| Edge | `dee22b84651f9f98abf9982bd0754fb2dda5536fedd0a2c9b5964276a3427ddc` | hl-edge `5fbb7711cc371996c705baa1e9b86325cb7c1511` |
| Route DB | `e0e53cfa0884f3cc216a621033e4f38dceb49e52218ac77facc8e48f02973093` | official postgres `16.15-alpine3.24` |

Resources: `ola42test_core`, role `ola42test` / DB `hl_ola42test`, bucket
`hl-ola42test` and its unique storage user; `ola42edge_edge`,
`ola42edge_route-db`, `ola42edge_routes` private network/volume, and namespaced
Docker secrets/configs. Core/edge/route DB limits are 1280/256/256 MiB,
reservations 768/64/128 MiB. All three pin to one live-capacity-qualified
Landlock worker; the route volume never moves to an empty volume on another node.
The operator refuses unowned names and verifies ownership before retrying.

`preflight` requires 5 GiB free disk on manager and worker, 640 MiB available
manager memory, and 3 GiB available worker memory before the core exists
(1.5 GiB for subsequent edge operations). It validates configured and live
Postgres connection budgets. Ordinary fleet services retain their versions;
the disposable bundle refuses shared embedder mutations, shared secret refresh,
and all image pruning. The fleet mutex is mandatory, with no unlocked fallback.

Execution order:

1. `preflight`: read-only live capacity / collision checks.
2. Supply only bot token, signing secret and OIDC client secret in a SOPS-encrypted
   dotenv bundle (`bot_token`, `signing_secret`, `client_secret`) through the
   production-environment secret `OLA42_SLACK_CREDENTIALS_SOPS`. Encryption uses
   the repository's public age recipient. Plaintext never enters Git, workflow
   inputs, logs or local files. The prepared credentials persist encrypted in
   `/opt/hl-fleet/slack-acceptance/ola42test/` on the operator's existing bind mount.
3. `prepare`: validates the bot using Slack
   [auth.test](https://docs.slack.dev/reference/methods/auth.test/) and
   [users.info](https://docs.slack.dev/reference/methods/users.info/), including
   team, bot user and `profile.api_app_id`; generates independent core/edge keys.
   Re-running prepare refuses to replace prepared credentials.
4. `core`: provision the fixed candidate and bootstrap the approved owner;
   verify owner role, active Swarm task image and public version/readiness.
5. `edge`: create the isolated edge/DB and initialize its schema; no route is
   activated by startup or this operation.
6. `route`: explicitly add the one approved Stevinhq route. Verify unsigned
   rejection, signed challenge and a deliberately invalid signed event reaching
   core schema validation (422). This probe cannot admit a user turn.
7. `verify`: repeat exact task/config/build and authenticated transport receipts.
8. `pause`: revoke only this test route, retaining all data and the Slack SSO app.

After receipt collection, enable Slack events at
`https://ola42edge.stevin.app/slack/events`. Login at
`https://ola42test.stevin.app` with the approved admin email, then explicitly
link Slack under Account. Only then run real message acceptance. Do not treat
the synthetic transport probe as a real Slack message or identity receipt.

Local checks: 145 tests passed (121 existing + 24 deployment-boundary checks),
shell syntax and Docker stack schema passed. Linux CI also passed at the exact
operator code commit `2cba11623386a7bc449ef2cd493e11c02a9cc3d1`,
[run 42104047650](https://github.com/SeekMi-Technologies/hl-ops/actions/runs/42104047650).
The earlier manager-only diagnostic run was
[42095390019](https://github.com/SeekMi-Technologies/hl-ops/actions/runs/42095390019):
7 nodes Ready/Active, about 22 GiB manager disk free, no same-name test services.
Both new hostnames now serve the isolated services.

Deployment receipts (November 5):

| Check | Receipt |
| --- | --- |
| Live capacity/collision | [42102260854](https://github.com/SeekMi-Technologies/hl-ops/actions/runs/42102260854), passed; selected `vmi3573749` |
| Encrypted state + Slack token identity | [42102406582](https://github.com/SeekMi-Technologies/hl-ops/actions/runs/42102406582), passed |
| Core provisioning | [42102528679](https://github.com/SeekMi-Technologies/hl-ops/actions/runs/42102528679), resources/owner created; final Python HTTP probe failed |
| Read-only core recovery check | [42104055492](https://github.com/SeekMi-Technologies/hl-ops/actions/runs/42104055492), passed without re-provisioning; exact image, public version/readiness and owner verified |
| Dedicated edge and route database | [42104243106](https://github.com/SeekMi-Technologies/hl-ops/actions/runs/42104243106), passed |
| Route activation and signed transport | [42104527917](https://github.com/SeekMi-Technologies/hl-ops/actions/runs/42104527917), passed; unsigned401, signedchallenge, edge-to-core422 negative probe |

All mutating runs verified other fleet service versions unchanged. Public core
build is exactly `317c9218e109542f678bce4887df9efb620c9268`. The scoped health probe
uses the same HTTP client identification as the existing public-phone operator;
`core-check` is available to verify an existing core without replaying provisioning.

Live PG has `max_connections=250` while the repository says 300. The gate now
reads each running core's actual pool settings (conservative defaults when absent)
and compares their combined worst case with the live server limit. Including this
candidate and 30 reserved connections, the ceiling is 158; observed client
connections were 41–43. No database settings, reserves or other org pools changed.
The worker with only 255 MiB disk free was excluded; it was not cleaned or modified.

Only ciphertext was stored in GitHub production `OLA42_SLACK_CREDENTIALS_SOPS`;
the app's bot token, signing secret and OIDC client secret were read with explicit
owner consent and encrypted locally in memory. Prepared core/edge secret material
persists only in SOPS ciphertext and scoped Docker secrets.


## Bounded behavior probes

The existing guarded operator accepts four additional modes. They execute a
separate Python process in the exact ola42test core container through the existing
secret entrypoint. They do not restart an app, replace a service/config, change
permissions, rotate credentials or alter any other org. The feature-ref guard,
fleet mutex, exact image checks and other-service version checks still apply.
No new secrets or third-party dependencies are introduced.

### Core duplicate replay

`dedupe-replay` requires the already accepted first test-channel event key in
webhook_seen, received within one day, plus exactly one eligible linked Slack owner.
It submits that SAME timestamp as app_mention and message, freshly HMAC-signed,
directly to the candidate core. Both responses must explicitly say duplicate.
Absent key/ambiguous owner is an abort, never permission to admit a new message.
The reconstructed marker text is not a byte-for-byte Slack capture. This proves
the core admission tail, not Slack's retry transport or a new edge delivery.

### Isolated outbox failure and replay

`outbox-probe` creates a connection-private temporary outbox copied from the live
schema, with its own temporary sequence, using one dedicated DB connection. The
normal worker cannot see these rows; no public outbox rows/sequence are advanced.
The native temporary objects expire on connection close. PostgreSQL documents
LIKE/default copying and temporary relation scope at
https://www.postgresql.org/docs/current/sql-createtable.html ; pool lifecycle is
https://www.psycopg.org/psycopg3/docs/advanced/pool.html .

The probe calls the production App.deliver and the actual 60-second outbox worker.
A wrapper passed through SlackChannel's supported client argument rejects part B
once, BEFORE its network send, with a controlled429. All remaining calls use the
real Slack SDK and existing bot token. The worker must replay only the owed part B.
Two short English texts are visible as replies to the existing test-channel root:

- OLA42-OUTBOX-<random-run-id> part A
- OLA42-OUTBOX-<same-run-id> part B

Target: slack:T0CEVA9UKS4:C0CFAGRGV9U, root1793920672.009589, #slack-sso-test.
The receipt must contain the two real Slack timestamps, the failed-to-sent transition
and attempts2. Reopen Slack and independently confirm each marker occurs once.
The JSON pass alone is not that UI readback. A real provider outage, application
crash/restart recovery and exactly-once delivery after an ambiguous timeout are
NOT established by this controlled test. If the real send becomes unknown, stop
and inspect the marker before any rerun; do not manufacture a second attempt.

### Real foreground approval and read-only observer

The initial run_in_background request was refused by the model before any tool
call ([trace](https://trace.stevinhq.com/run/af5209a26718d34c1b2020fe6e6c5cf1?env=ola42test)).
Its audit42143623486 was not_run, not a cancellation pass. The replacement uses
cancel_automation: the candidate SDK tool has unconditional needs_approval=True
before its body performs a lookup, independent of background-dispatch support.

First run approval-prepare. It verifies the linked owner and absence of activity
for a fresh nonce, and REQUIRES the isolated org's automation table empty. No
fixture automation is created. The nonce itself is the precise nonexistent target
ID. An existing automation aborts readiness before any request may be sent.
The structured ready receipt carries the full request text and stores a non-secret
checkpoint. Ready is not acceptance passed.

Send that request once in the original selected channel thread with the real bot
mention. The requested cancel_automation call targets only the prechecked absent
ID; do not choose any real automation, create one, or approve/resume the action.
The SDK should pause before lookup/execution, and Slack's foreground delivery must
dismiss the pending approval without resuming and post cancellation text.

Run approval-audit. Passing requires one actual saved cancel_automation approval
with EXACTLY automation_id=the fresh nonce, terminal dismissed status, actor
system:slack-degrade, no task_id, zero marker tasks and the automation table still
empty. Wrong tool/arguments/target or any existing automation fails. No serialized
RunState, tool arguments, people or credentials are printed by the observer.

The checkpoint expires after one hour; each new test needs a new approval-prepare.
SQL scopes the nonce, checkpoint time, original thread and current linked owner
sender. Historical or other-thread decisions cannot pass. Model-only refusal stays
not_run. No synthetic approval is inserted. This covers cancellation at the real
SDK interruption; it does not establish authorization to delete an existing
resource. Full background/board approval resumption still waits F1.

All HTTP calls in the SDK's supplied aiohttp session have a real ten-second total
timeout (the SDK timeout alone does not replace a supplied session's timeout).
The outbox coroutine is bounded at115seconds and the independent probe process at
140seconds, inside the manager's180second SSH deadline. These bounds affect only
the new probe process; they do not change the running app.

### Launch gate and local verification

Preparation does not send Slack messages. Before publication/live dispatch, present
the exact changed files/test results and the two texts above to the owner. The
owner's earlier preparation approval is not a new push or live-send approval.
After publication approval, these modes use the existing manager-diagnostics.yml
feature-ref lane, recording_operation=none and prune_unused_images=false.

Network-free tests cover guard failures, seen-key/owner requirements, duplicate ACKs
and approval audit pass/fail/not_run. Additional tests run the production schema on
real ephemeral Postgres when the reviewed HIDE dev environment is installed. They
verify temporary table/sequence isolation and the unmodified production worker's
60-second replay with a deterministic SDK. Those optional integration tests skip
explicitly in an ops-only environment; neither a skip nor the fake SDK is a live
Slack acceptance receipt. HIDE product files and existing tests stay unchanged.


## Recorded live behavior receipts before the replacement case

Published source8a040027 passed [Linux CI42138740685](https://github.com/SeekMi-Technologies/hl-ops/actions/runs/42138740685):
172passed/5explicit optional-runtime skips. Local177cases included those runtime/PG checks.

- [Core duplicate replay42138838342](https://github.com/SeekMi-Technologies/hl-ops/actions/runs/42138838342):
  two explicit duplicate acknowledgments for the known event timestamp, no new model run.
- [Controlled outbox42138970609](https://github.com/SeekMi-Technologies/hl-ops/actions/runs/42138970609):
  production worker settled the temporary ledger after one controlled pre-send rejection.
  Native Slack readback showed exactly one part A and one part B in the selected original
  test thread, with two distinct real message receipts about60seconds apart. This remains
  the bounded test described above, not provider-outage or crash-recovery acceptance.
- [Approval preparation42139241119](https://github.com/SeekMi-Technologies/hl-ops/actions/runs/42139241119):
  ready checkpoint only. Its fresh request must be sent by the owner before audit can pass.
  No synthetic approval was inserted and no real owner approval request is claimed here.

All three runs confirmed other fleet service versions unchanged. Existing candidate image,
OAuth scopes and service configuration were preserved. Two-user admission/privacy and
selected Feishu-to-Slack delivery remain open; F1/F2 and launch prompt work remain gated.
