# Per-org Slack sign-in credentials

Slack OIDC uses optional per-org Docker secrets. The shared callback broker does
not require a shared OAuth client. No Slack keys are added to SHARED_SECRETS.
The org-secret workflow accepts slack_client_id and slack_client_secret; values
travel through stdin, SOPS ciphertext and per-org secret mounts, never config
TOML, command arguments, PR prose or logs. Entry exports HL_SLACK_CLIENT_ID and
HL_SLACK_CLIENT_SECRET; database maintenance tasks receive neither.

Use the org's approved Slack client and register the broker callback
https://connect.stevin.app/auth/sso/slack/callback with openid/profile/email.
An unbound Slack identity first signs in through an existing method and links
Slack on Account; subsequent Slack sign-ins resolve the same canonical person.

## Completed OLA-18 acceptance

HIDE PR1043 merged the implementation and accepted decision note. The independent
ola18test org was created only for this acceptance; the owner then requested
retiring unnecessary test orgs and branches. Its temporary registry, credentials,
provision/fixture/proof workflows and test-only operator code are removed here.
Generic per-org credential delivery and its isolation/entrypoint tests remain.
The tests use temporary synthetic org configs and need no deployed test org.

Real Stevinhq OAuth through the shared broker passed unbound-login refusal,
authenticated Account binding and explicit logout followed by Slack-only login
to the original canonical member. Final DB proofs kept two synthetic people and
one Slack alias, unchanged email/eligibility and no mailbox-ownership stamp.
Evidence remains in the issue and immutable workflow runs:

- https://github.com/SeekMi-Technologies/Hidden_Layer_Internal/pull/1043
- https://linear.app/ola-technologies/issue/OLA-18/slack-sso-via-the-shared-broker
- https://github.com/SeekMi-Technologies/hl-ops/actions/runs/41955153354
- https://github.com/SeekMi-Technologies/hl-ops/actions/runs/41955156837
- https://github.com/SeekMi-Technologies/hl-ops/actions/runs/41959906030 (retirement)

Sandbox received no candidate image, fixture or Slack binding; its temporary
ciphertext preparation was restored exactly. The dedicated test org is retired
through the normal one-org deprovision workflow. Shared services, global recording
and other orgs are unchanged. A future real acceptance should use a newly approved
isolated org, then retire it after recording results.
