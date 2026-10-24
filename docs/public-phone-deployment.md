# Public phone deployment

Authorized by Ziyue: push/PR, Linux CI, deploy independent public demo orgs, reuse the
Hong Kong number, buy a new US number, connect Twilio/SIP, then human call acceptance.
The owner asked to reuse the existing provider project rather than create projects.

## Contract

- stevinhk: +852800938093; stevinus: +19782051112 (purchased, $1.15/month).
- Separate org databases, roles, JWTs, consoles, journals and per-call contexts.
- Anonymous public SIP, 600-second call limit, no raw audio, no Docs/member tools.
- Reuse the existing shared Live key and project. A small standalone notification
  router at sip.hl.olatech.ai verifies provider signatures before selecting a fixed
  HTTPS destination. It forwards original bytes and signature headers. x-hl-org is
  only routing metadata; downstream one-use capabilities remain the authorization.
- Missing x-hl-org routes to Acme to preserve existing verified callers. Unknown or
  duplicate routing hints are rejected. The router cannot call accept/reject APIs.
- One provider webhook, switched only after all three forwarding paths are tested.
  Acme application/service/number stay unchanged; its notifications pass through
  the new router after cutover. Rollback restores the existing Acme webhook URL.
- Scope-limited operator workflow uses an isolated bundle and the current fleet
  provisioning modules. It must not roll existing cores or shared infrastructure.
  Shared helper paths are guarded to allow reads only. Snapshot other service versions
  before and after. Fail closed on occupied org names, schema/health/build mismatch.
- Secrets are generated/encrypted without plaintext files. Existing Twilio/signing
  secrets are copied inside the fleet operator; only ciphertext returns to GitHub.
- Retain databases and call evidence on rollback; disable routing/stop new services.

## Backlog

- [x] Public application and per-call isolation (HIDE PR #939).
- [x] Purchase US voice number and verify HK inventory.
- [x] Notification router, deployment profile, scoped operator and tests.
- [x] Independent correctness and security reviews, Linux CI and immutable image.
- [x] Provision, verify health/isolation and forwarding, switch webhook/number URLs.
- [ ] Human PSTN acceptance; Docs MCP remains deferred to #927.

## Validation boundary

### Authorized update: 2026-10-23

The owner authorized merging application #939 then #971, deploying only stevinhk and
stevinus, and verifying them. Both merges are complete; the final main build is
81e52126fa184f181a89cec99d5270a0b6269308. The #971 integration tree is identical to
the reviewed Linux CI tree; 438 combined regressions pass after merging #939.

Extend the existing scoped operator with inspect/upgrade modes. Inspect records the
current immutable image, build, public configuration, and active calls. Upgrade requires
an exact current-image match, the reviewed candidate build, zero pending migrations,
no active calls, one replica and the public 600-second policy. It updates only the
target service image, preserving its environment, secrets, networks and configuration.
An org-local SHARE table lock rechecks the active count and fences new admission writes
through convergence or rollback. New calls may need to redial during this maintenance
window; the fence is released on every exit. Readiness failure remains fail-closed.
Fenced operations have bounded timeouts below the session lifetime and verify lock
ownership before image changes, readiness checks and rollback. Loss of the fence stops
further image changes rather than blindly restarting over newly admitted callers.
On failed readiness/build/convergence checks, restore the previous image and verify it.
The update uses Docker Engine's versioned service API with the complete inspected
spec and only its image replaced. The CLI's default-field rewriting is avoided, while
strict full-spec comparison stays enforced. Definite initial HTTP rejections do not
roll back another writer; ambiguous responses reconcile under the admission fence.
Recovery advances the service version even when the old image is still visible, so a
delayed original request cannot commit after admissions resume.
All other fleet service versions must remain unchanged. No helper may rotate shared
secrets, change routing or perform database migration in this update.

Ordered work: scoped upgrade guards and regressions; independent high-risk deployment
reviews; inspect both orgs; deploy HK then US at one immutable candidate; verify readiness,
build, admission policy and repeated read-only tool requests. A human PSTN/audio result
must be reported separately from application and backend probes.

The scoped update and verification delta passes 125 operator/router/config/secret regressions and shell
syntax checks. Two fresh independent correctness and security reviews report no remaining
introduced P0/P1 after closing the admission race. A real temporary PostgreSQL probe
confirms write exclusion, concurrent read access, release on exit and refusal of active
calls. The operator's psql handshake and rollback cleanup were independently replayed.

Post-deploy `probe` runs inside the exact worker task through its existing secret shim.
It creates uniquely identified synthetic admissions (six repeats, two simultaneous and
three withheld IDs), checks 600-second TwiML and session isolation, and ends only those
probe rows through the application API. It starts no carrier/SIP audio session. Where
the restaurant tool is configured, three identical read-only requests use the actual
anonymous phone pipeline and emit trace IDs without customer response data. A disposable
pipeline uses the existing GrantSource injection to retain only the real role's agent
use, data read and memory recall permissions; every other permission stays denied.
No persisted policy or production runtime object is patched. Progress only establishes
that a request returned: successful MCP output must be verified from its Langfuse trace
before reporting a completed lookup. An org
without that integration reports a tool-probe skip. No booking or business write is
requested; approvals are not confirmed. Human PSTN/audio remains separate acceptance.

Application commit `9c48bbf0428d83dd08a43af25b5e15ae8dc0bc42` passed full Linux CI
39530446219 and image build 39530443648. Immutable image:
`ghcr.io/seekmi-technologies/hidden-layer@sha256:70e104dfe983ae311f92394d7d41d512da0f83597e2f7aae0c42b4e640057265`.
Ops focused suite: 95 tests, including read-only live acceptance probes; Linux checks
39532171843/39532167176 passed on `2ed99fa`.

Capacity preflight 39531443959 passed for all four Landlock workers and the Postgres
connection budget. Both orgs' credentials are prepared in encrypted storage. Initial
HK provisioning stopped before mutation because the admin URI was passed as PGDATABASE;
the operator now uses canonical `psql -d` connection handling. Retry 39532169630 passed:
one running task at the exact image, independent database, owner, migration head,
public readiness/build, and unchanged versions for all other services.
US provisioning 39532778695 passed the same checks. SIP router deployment 39533341708
verified two running tasks at the exact application image and hashed router config,
public readiness, and unchanged versions for all existing services.

Live verification 39533595656 passed all three signed forwarding paths and reciprocal
demo database isolation. OpenAI's existing webhook now reads `Stevin SIP router` at
`https://sip.hl.olatech.ai/webhook/live_sip`, retaining its signing secret and
`live.transport.incoming` subscription. Twilio readback confirms POST
`https://stevinhk.hl.olatech.ai/api/phone/incoming` for +852800938093 and POST
`https://stevinus.hl.olatech.ai/api/phone/incoming` for +19782051112.
The existing +18583844047 remains routed to Acme. The Hong Kong toll-free number
supports domestic callers; use the US number for the user's initial acceptance.

All application and operations PRs remain open; deployments use the reviewed
immutable candidate. Human phone audio/turn-taking, hangup and reconnect isolation
are still pending. Docs MCP remains deferred; the current prompt says it is unavailable.

The `verify` mode signs malformed events without admission capabilities. It checks
each downstream signature gate and confirms the router's selected destination in
captured status-only logs; no call can reach dispatch. It also checks reciprocal
database CONNECT denial between the two demo roles. This does not substitute for
human PSTN acceptance after provider and number routing is configured.

Initial complete native macOS ops run: 318 passed, 33 failed. One introduced failure
was the existing CodeAct opt-out registry: both intentionally restricted public orgs
are now declared there. Other failures include Bash 3.2 mapfile and stale historical
MARK13/MARK12/memory-scope/refactor assertions; those four non-shell failures reproduce
on untouched a183173. The new Linux gate covers the public router/operator/config
contract and canonical secret materialization and org generation dependencies. It does
not claim the unrelated historical full ops suite is green. HIDE's complete Linux
quality gates remain required for the exact deployed application image.
