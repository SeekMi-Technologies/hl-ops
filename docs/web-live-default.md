# Browser Live default

Browser Live is enabled by default through `HL_WEB_LIVE_ENABLED` in `base.toml`.
An organization's config can explicitly set it to `false`. Its browser origin uses
the application's existing `HL_PUBLIC_URL`, computed per organization by the renderer;
an existing explicit `HL_PHONE_PUBLIC_ORIGIN` remains the application override.

This default does not enable phone Live, phone verification, or Twilio. Browser voice
uses the existing `realtime_api_key` target and entrypoint mapping. A deployment without
a credential shows setup guidance on the Live page and refuses voice admission; the
rest of the console remains available.

All organizations select the shared Live key. Legacy organization-specific values
are retained but ignored; there is no org override or fallback. See [the integration
and operator sequence](shared-live-key-plan.md). The application setting remains
HL_REALTIME_API_KEY. The manual shared Live workflow saves ciphertext once; future
onboarding and normal upgrades automatically create the shared Docker secret when
absent. It never rotates an existing object or restarts other organizations.

## Rollout prerequisite

Deploy an application release implementing independent browser Live before applying
this default to an organization. The initial main release containing the Live port
still required phone Live whenever browser Live was enabled, so rendering the new
default against that older image can cause boot validation to fail.

Validate the matching application release on staging first, then upgrade the target
organizations before they inherit this default. Existing org-specific images need
their own compatibility check. Updating the base default does not itself upgrade an
application image or provision a provider credential.

The deployment workflow currently skips a config-push deployment when no organization
directory changed. A base-only edit therefore takes effect as subsequent deployments
render configuration. Do not combine this change with organization config edits or a
fleet rollout until their current images satisfy the prerequisite.

## Verification

Render existing and newly generated organizations to confirm the default, computed
public URL, explicit opt-out and shared-only voice selection. Preserve per-org
authentication credentials and least-privilege maintenance mounts. Run focused
renderer, credential, entrypoint and deployment tests. Confirm the app can boot with only browser Live enabled and no Twilio
configuration, still rejects unauthorized or cross-origin admission, and handles a
missing provider credential without disrupting the console. Real voice acceptance
requires a separately authorized provider session.
