# Per-org Slack sign-in credentials

Slack OIDC uses an optional **per-org** confidential client, delivered as Docker
secrets. The shared callback broker is transport, not a reason to distribute a
test app's credentials to every org. No Slack keys are added to SHARED_SECRETS.

For the selected org, save the app's existing Client ID and Client Secret as
temporary repository Actions secrets named `<ORG>_SLACK_CLIENT_ID` and
`<ORG>_SLACK_CLIENT_SECRET` (upper-case org). Do not paste values into workflow
inputs, config TOML, command arguments, PRs or logs. Send values over stdin to
`gh secret set`, or use GitHub's secret-entry UI.

Run the existing **org secret** workflow twice with the selected org and keys
`slack_client_id` / `slack_client_secret`, leaving overwrite false for initial
setup. Each workflow writes only that org's SOPS ciphertext to main. Remove the
temporary Actions source secrets after successful encryption. The ciphertext
commit does not itself deploy the org.

Deploy only the selected org with a reviewed, pinned HIDE image that implements
Slack OIDC (OLA-18). The normal deploy materializes `<org>_slack_client_id` and
`<org>_slack_client_secret`; render mounts those into the org core, and the
entrypoint exports HL_SLACK_CLIENT_ID / HL_SLACK_CLIENT_SECRET. Database-only
maintenance tasks receive neither credential. Missing keys leave Slack disabled.
No other org receives these keys or a shared fallback.

The app must register the fleet's HTTPS broker callback:
https://connect.stevin.app/auth/sso/slack/callback . Use only openid/profile/email.
Verify the selected org's public URL, broker config and Secure cookies. Test an
existing, setup-complete account: sign in with its existing method, link Slack
on Account, then log out and sign in with Slack alone. Confirm the original
canonical person and role persist, with no automatic account creation, email
linking or mailbox-ownership stamp. The broker must return to the selected org.

Record the prior image/digest and schema plan before deployment. Rollback
disables/detaches this org's Slack pair and restores the prior reviewed image
when schema compatibility permits; preserve account aliases and existing login
methods. Other orgs and shared OAuth providers need no changes.

## Sandbox acceptance fixture and proof

The manual **sandbox Slack SSO check** workflow is deliberately fixed to sandbox.
`inspect` records its exact image and content-free database counts; `prepare`
requires that exact image plus the temporary SANDBOX_OLA18_TEST_PASSWORD Actions
secret (at least 24 characters). It creates only the member fixture
ola18-slack-20261104@example.invalid via HIDE's normal account API before OAuth.
An existing fixture is reused only if its role and password already match; no
existing credentials, roles or aliases are overwritten. `proof` requires the
exact deployed image and reports the same person's ID/role/eligibility, unchanged
email/verification flags and hashes of Slack subjects, plus aggregate counts.

The private one-shot task inherits sandbox placement, mounts only its database
secret (plus the temporary fixture password during prepare), and is removed
after completion. Its temporary Docker password secret is removed too. It has
no published port, Slack client credentials, agent runtime or employee data dump.
The workflow shares deploy-sandbox concurrency with normal deployments. Remove
the Actions password source after prepare succeeds; keep the local test login
only in ignored, mode-0600 evidence storage until acceptance cleanup is decided.
