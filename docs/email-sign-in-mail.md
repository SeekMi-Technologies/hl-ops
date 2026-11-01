# Email sign-in mail (SMTP) — fleet rollout

The console's email code sign-in and email invitations (app PR #942) send mail through
`hidden_layer.mail`: backend `log` (default — the code is written to the core's log, no
network) or `smtp` (SMTP_SSL, port 465). Password login never depends on it.

The fleet uses ONE sending account. Its halves live where every other shared credential does:

| half | where | reaches the container as |
|---|---|---|
| `HL_MAIL_FROM`, `HL_SMTP_HOST`, `HL_SMTP_PORT` | `base.toml [env]` (an org may override `HL_MAIL_FROM` in its `config.toml`) | env |
| `smtp_username`, `smtp_password` | `shared/secrets.enc` → `secrets.sh shared` → bare docker secrets | `bin/hl-entry.sh` → `HL_SMTP_USERNAME` / `HL_SMTP_PASSWORD` |
| `HL_MAIL_BACKEND` | `base.toml [env]` — **not set until step 3 below** | env |

`render.py` attaches the two secrets only when they exist (`HL_PRESENT_SECRETS`), so a fleet
that has not provisioned the account still deploys; the app then runs on `log`.

## Rollout order

Boot validation in the app is fail-fast: `HL_MAIL_BACKEND=smtp` with any of host / username /
password missing refuses to start. So:

1. **App first.** Merge #942 and `upgrade all` (or roll the orgs you care about) with the base
   default — nothing in this file set yet. Images predating the setting ignore the keys
   (Settings is `extra=ignore`) but cannot send; they must be gone before step 3.
2. **Secrets.** Put the provider's SMTP username and app password into `shared/secrets.enc`
   without local sops: `gh secret set SHARED_SMTP_USERNAME` / `SHARED_SMTP_PASSWORD`, then run
   the **shared secret** workflow (`shared-secret.yml`, #123) once per slot — it re-encrypts
   on the manager with the fleet age key and commits ciphertext only. Set `HL_SMTP_HOST` and
   `HL_MAIL_FROM` in `base.toml`, then materialise the docker secrets: `bin/secrets.sh shared`
   on the manager (`provision.sh` does this when onboarding an org; a routine deploy does
   not). `secret smtp_username` / `secret smtp_password` must appear (blank values are skipped).
3. **Flip.** `HL_MAIL_BACKEND = "smtp"` in `base.toml [env]` (fleet: Zoho Mail, account
   `ola@olatech.ai`, `smtp.zoho.com:465`; the From must be that account or one of its aliases).
   A base-only edit does not trigger a deployment; each org picks it up on its next `bin/deploy.sh` / `upgrade`. Watch `/readyz`
   on the first org: a boot failure here means step 2 was incomplete, and reverting the line
   restores `log` without touching secrets.

Moving to Google Workspace (smtp.gmail.com:465, account `yuandong@stevinhq.com` + app
password, From `Stevin <noreply@stevinhq.com>`): set the NEW shared slots `smtp_google_username`
/ `smtp_google_password` (workflow sources `SHARED_SMTP_GOOGLE_*`), then `secrets.sh shared`.
`render.py` mounts them onto the same `smtp_*` files and overlays `base.toml [mail_google]`
only when both exist, so each org switches account, host and From together on its next deploy.
Remove the Zoho block and secrets once every org has redeployed.

Rotation: rotate the provider password, re-encrypt, `secrets.sh shared` — an in-use docker
secret is kept until the services release it, so follow with a rolling redeploy.

## Verification

`tests/test_mail_secrets.py` (shared-secret rendering, absent-secret deploy, log default),
`tests/test_secret_scripts.py` (entrypoint exports both variables without printing them). Live
acceptance: request a code on an org's `/login` after step 3 and read it from the inbox, not
the log.
