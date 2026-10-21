# Public phone deployment (proposed)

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
- [ ] Notification router, deployment profile, scoped operator and tests (in progress).
- [ ] Independent correctness and security reviews, Linux CI and immutable image.
- [ ] Provision, verify health/isolation and forwarding, switch webhook/number URLs.
- [ ] Human PSTN acceptance; Docs MCP remains deferred to #927.

## Validation boundary

Initial complete native macOS ops run: 318 passed, 33 failed. One introduced failure
was the existing CodeAct opt-out registry: both intentionally restricted public orgs
are now declared there. Other failures include Bash 3.2 mapfile and stale historical
MARK13/MARK12/memory-scope/refactor assertions; those four non-shell failures reproduce
on untouched a183173. The new Linux gate covers the public router/operator/config
contract and canonical secret materialization and org generation dependencies. It does
not claim the unrelated historical full ops suite is green. HIDE's complete Linux
quality gates remain required for the exact deployed application image.
