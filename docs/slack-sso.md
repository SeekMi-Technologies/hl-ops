# Per-org Slack sign-in credentials

Slack OIDC uses optional per-org Docker secrets. The shared callback broker does
not require a shared OAuth client. No Slack keys are added to SHARED_SECRETS.
The org-secret workflow accepts slack_client_id and slack_client_secret; values
travel through stdin, SOPS ciphertext and per-org secret mounts, never config
TOML, command arguments, PR prose or logs. Entry exports HL_SLACK_CLIENT_ID and
HL_SLACK_CLIENT_SECRET; database maintenance tasks receive neither.

## Independent OLA-18 acceptance

The owner selected a new ola18test org after the original sandbox candidate was
found to have in-progress tasks and was identified as another developer's org.
No candidate image, test account or Slack binding was deployed to sandbox. This
change restores sandbox/secrets.enc byte-for-byte to its pre-test-preparation
blob, alongside adding ola18test. The existing multiple-org config-push guard
selects no automatic deployment; its actual shell is exercised by a test.
Provision ola18test explicitly only after reviewing this change.

ola18test has a fresh database/role, JWT/admin credentials, artifact storage and
service. Its SOPS-encrypted credentials include Ola SSO Test's client pair. It
is excluded from fleet-wide image upgrades; code execution, CLI sandbox and
browser/phone voice admission are disabled. The registered callback remains
https://connect.stevin.app/auth/sso/slack/callback with openid/profile/email.

The OLA-18 Slack SSO acceptance workflow has five manual modes:

- preflight: read the PG budget, eligible workers' real free memory/disk, and
  sandbox placement. Require at least 2 GiB available memory and 3 GiB disk; the
  acceptance org must use a different worker from sandbox.
- provision: require an immutable reviewed image and full code SHA, plus a pin
  to a worker that still has headroom. Use an isolated fleet-operator bundle and
  the normal provisioning scripts. Ownership markers refuse existing unrelated
  resources. Shared secret rotation and embedder mutation are blocked. Audit
  other services' version indexes before/after; only ola18test_core may change.
- inspect: content-free DB/identity/task counts plus exact image/config.
- prepare: require the inspected exact image and temporary OLA18TEST_PASSWORD
  Actions source (at least 24 characters). Create only the named member fixture
  ola18-slack-20261104@example.invalid through HIDE auth.create_user before OAuth.
  Reuse it only when the existing role/password match; never reset credentials.
- proof: read the original fixture ID/role/eligibility, unchanged email and
  verification flags, aggregate counts and hashes of Slack subjects.

Inspection/fixture tasks are private, bounded one-shots with only their own DB
secret and, during prepare, a temporary password secret. They inherit the org
placement, publish no port and are removed afterward. The workflow serializes
with deploy-ola18test. Remove the temporary Actions password source after prepare;
local test logins stay in ignored mode-0600 files.

Verify no automatic Slack admission first, then password login, Account linking
through the shared broker, logout and Slack-only login. Compare browser and DB
canonical identity, role, person/alias counts and email-ownership state.
The successful local direct-HTTPS test alone is not shared-broker acceptance.

Rollback affects only ola18test: disable/detach its Slack pair and restore its
exact prior image when schema-compatible. Preserve identities unless explicitly
retiring the disposable test org. No existing developer org needs a rollout.
