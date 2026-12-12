# hl-ops — Hidden Layer fleet operations (PRIVATE repo)

Per-org deploy config, encrypted secrets, and the tooling that turns a customer into a running,
URL'd container. **Private.** The app code lives in `Hidden_Layer_Internal`; nothing here ever
goes into that public repo. The app image is scoped to one org — all fleet powers (create a DB,
mint a secret, deploy a stack) live here and run from CI or an operator machine, **never inside a
container**.

## How it fits together

```
 code repo (public)  push org/acme ─▶ Actions: test+gate ─▶ build ghcr…:acme-<sha>
                                                            └─ repository_dispatch ─▶ hl-ops
 hl-ops  (private)  edit orgs/acme/{config.toml,secrets.enc} ─▶ Actions (deploy) ◀─┘
                        sops-decrypt ─▶ docker secrets ─▶ render.py ─▶ ssh manager:
                        docker stack deploy acme         (rolling update + /readyz smoke)
                                     │
   Cloudflare *.<domain> ─▶ Traefik (wildcard cert) ─▶ Host(`acme.<domain>`) ─▶ core:8080
        shared Postgres: db hl_acme   ·   shared pgvector: hl_mem_acme
```

## Layout

```
base.toml               shared non-secret config + [fleet].domain / registry   (EDIT domain!)
.sops.yaml              SOPS age recipient rule                                 (EDIT recipient)
shared/secrets.enc      fleet-wide secrets (DeepSeek/Composio/Langfuse/SMTP)    (from *.example)
orgs/<org>/config.toml  per-org non-secret config
orgs/<org>/secrets.enc  per-org secrets (jwt, pg pw, admin, optional Realtime)   (from *.example)
traefik/stack.yml       the one-time ingress stack (+ dynamic.yml wildcard cert)
shared-postgres/        the shared Postgres + pgvector compose (plain container on the manager)
bin/render.py           authoritative stack generator (base+org → JSON compose)
                        computes LANGFUSE_TRACING_ENVIRONMENT=<org> for native Langfuse slicing
bin/hl-entry.sh         container entrypoint: secret files → HL_* env, then exec argv
bin/secrets.sh          SOPS → docker secrets (shared | org)
bin/embedder.sh         shared embedder sidecar ensure/update — one task per node
                        labelled `embedder=true`, idempotent (a matching spec is a no-op,
                        NOT a roll); `--recreate` for the one-time replicated->global move
bin/deploy.sh           routine rolling (re)deploy of one org + /readyz smoke
bin/webui-org-rollout.sh  one org's webui image swap (webui-org-release.yml); never core
bin/provision.sh        onboard one org (DB + role + secrets + schema + deploy + admin)
bin/_pgenv.sh           sourced: HL_PG_* out of the rendered spec + the pg client image
bin/db-inspect.sh       one org's schema state as KEY=VALUE (what the bot's cards read);
                        takes a CANDIDATE image, so an org on an older tag can still be
                        asked what deploying the new one would do to it
bin/db-survey.sh        the same for the whole fleet, as a table
bin/db-backup.sh        pg_dump one org (deploy.sh runs it before any migration)
bin/db-restore.sh       reload one org from a dump — destructive, operator-only
bin/db-rehearse.sh      migrate a COPY and diff it against a clean database
bot/                    fleet-admin Slack bot: one-click onboarding + upgrades (see §G)
.github/workflows/      hl-ops deploy pipeline (repository_dispatch / config-push)
```

The matching **build + dispatch** workflow lives in the code repo at
`Hidden_Layer_Internal/.github/workflows/deploy.yml` (builds `core:<org>-<sha>` on an `org/*`
push, then `repository_dispatch` → this repo).

`<domain>` = your apex (set `[fleet].domain` in base.toml); `<org>` = lowercase slug.

---

## A. One-time fleet setup

1. **Swarm** — on the manager: `docker swarm init --advertise-addr <tailscale-ip>`; join workers.
2. **Overlay net** — `docker network create -d overlay --attachable traefik-public`.
3. **Cloudflare** — DNS `*.<domain>` → manager ingress IP, **proxied**, SSL **Full**. Create a
   Cloudflare **Origin CA** wildcard cert for `*.<domain>`.
   `docker secret create hl_wildcard_cert origin-cert.pem` and `… hl_wildcard_key origin-key.pem`.
4. **Traefik** — `docker stack deploy -c traefik/stack.yml traefik`; hit `https://x.<domain>`
   → Traefik 404 proves routing + TLS.
5. **Shared datastores** — `shared-postgres/docker-compose.yml` → `/srv/shared-postgres/` on the
   manager with a `.env` (`POSTGRES_USER`/`POSTGRES_PASSWORD`, not committed), `docker compose up -d`.
   Its `max_connections` must equal `base.toml [fleet].pg_max_connections`; the fleet bot refuses an
   onboard past that budget (#81).
6. **Shared embedder** — label the shared-services nodes, then let `bin/deploy.sh` keep it
   alive: it calls `bin/embedder.sh` with `[fleet].embedder_image` from `base.toml` (its own
   pinned tag — *not* the deploying org's, see below). The service is `global` on `hl-data`,
   one task per labelled node; org cores reach it by overlay DNS at
   `HL_EMBEDDING_BASE_URL=http://embedder:8100/v1` — there is no published host port.

   ```
   docker node update --label-add embedder=true box3
   docker node update --label-add embedder=true iZrj90f9nb3lghbl578i61Z
   ```

   Put the label on nodes that are NOT in `[fleet].core_node_labels`, so the embedder and the
   org cores never compete for the same box. Two things this arrangement is buying, both of
   which have actually bitten:

   - **It does not roll on somebody else's deploy.** `deploy.sh` used to pass the deploying
     org's image tag, so the one sidecar all 13 orgs embed through was re-imaged and
     stop-first rolled several times a day — and ran whatever version the last org happened
     to deploy. Bumping it is now explicit: edit `[fleet].embedder_image`, run
     `bin/embedder.sh <tag>` (the value must be built from the same `constraints.txt`, since
     the fastembed version is what keeps vectors byte-identical).
   - **Losing one node is not a fleet outage.** It used to be a single replica pinned to the
     1.87 GiB manager, alongside traefik, fleetbot, shared-postgres and the devboards — the
     last two invisible to swarm's scheduler. The node global-OOM'd and the kernel killed the
     embedder, which is always the largest RSS on that box.

   Changing the mode needs a remove + create, so a service still in the old `replicated` shape
   is reported and left running rather than rolled mid-deploy; do it deliberately with
   `bin/embedder.sh <tag> --recreate`. Let each new node's first task download the model itself
   (235 MB from HuggingFace, well under a minute from the Alibaba boxes).

   **Do not copy a cache volume between nodes without checking it.** fastembed 0.8 first looks
   for a local snapshot and, when there is no `files_metadata.json`, trusts any snapshot
   directory that exists — so a partial download (`blobs/*.incomplete`, no `model_optimized.onnx`
   under `snapshots/`) makes every task exit 1 with `NO_SUCHFILE`, forever, instead of
   re-downloading. The manager's old `hl_embedder_cache` was exactly that (a download cut off on
   2026-07-08), and seeding the new nodes from it took the fleet's embedder down for ~12 minutes
   on 2026-09-14; emptying the volumes let the tasks download and recover. A volume is only
   seed-worthy if `find -L <mountpoint> -name model_optimized.onnx` prints a 235,052,644-byte
   file. An empty volume is always safe.
7. **Keys** — `age-keygen -o age.key`; put the PUBLIC recipient in `.sops.yaml`, the PRIVATE key
   in the `production` GitHub Environment secret `SOPS_AGE_KEY`.
8. **Shared secrets** — fill `shared/secrets.example.env` → `sops --encrypt … > shared/secrets.enc`;
   `bin/secrets.sh shared` (or let the first provision do it). To set or rotate ONE slot later
   without local sops: `gh secret set SHARED_<KEY>` (e.g. `SHARED_SMTP_PASSWORD`), then run
   **shared secret** (`shared-secret.yml`) with that key — it re-encrypts on the manager and
   commits ciphertext only, exactly like `org-secret.yml`; follow with `bin/secrets.sh shared`
   on the manager (a routine deploy does not re-materialise shared secrets; a provision does).
   The Live key keeps its own create-only workflow (§5 below).
9. **CI** — set `production` env secrets on hl-ops (`SSH_HOST/USER/KEY`, `SOPS_AGE_KEY`,
   `GHCR_USER/TOKEN`); set `HLOPS_DISPATCH_TOKEN` on the code repo (its
   `.github/workflows/deploy.yml` is already in place — the dispatch step stays inert until
   that token exists).

## B. Onboard a new org (~10 min of human input)

> **Preferred path:** `deploy <org> <admin_email>` in the fleet-bot ops channel does all of
> the below in one confirmed click — see §G. The manual steps remain the reference (and
> the fallback if the bot is down).

1. **Pick the slug.** No Feishu app is pre-created anymore — Feishu is connected after deploy from
   the web console (see step 4), which creates or picks an app on Feishu's side and stores the
   creds in the org's DB. So there is no pre-deploy Feishu cred collection.
2. **Add the org dir:**
   ```
   cp -r orgs/acme orgs/<org>
   # edit orgs/<org>/config.toml  (github target, ingest, cors)
   cp orgs/<org>/secrets.example.env s.env   # fill; jwt_secret + pg_password fresh & UNIQUE
   sops --encrypt s.env > orgs/<org>/secrets.enc && shred -u s.env
   git add orgs/<org> && git commit -m "onboard <org>" && git push
   ```
3. **Provision** (on a manager, or via the `workflow_dispatch`):
   `PG_ADMIN_URL=… PG_HOST=… bin/provision.sh <org> ghcr.io/seekmi-technologies/hidden-layer:main-<sha>`
   — creates DB `hl_<org>` + role, materializes secrets, `hl init-db`, deploys, bootstraps admin.
   Idempotent.
4. **Verify + connect** — `curl https://<org>.<domain>/readyz` → 200; log into the console;
   **Connect Feishu** (the link opens Feishu's page — create or pick an app; the bot comes online
   with no restart), plus Composio/GitHub/Notion — all Tier A live config.
   While on Feishu's app page, grant the **message resource download** scope (`im:resource`).
   Audio transcription refuses without it and says so with a console link; images just quietly
   stay text handles, so this is the step that keeps "the bot ignores my screenshots" from
   being a mystery later.
5. **Browser Live** — enabled by default for compatible application releases, independently
   of phone Live and Twilio. First deploy the application that supports independent browser
   Live (see [rollout prerequisite](docs/web-live-default.md)). One provider key is shared
   by all current and future orgs, like the DeepSeek key. For initial fleet setup:
   - Save the provider key as the GitHub **Repository Secret** `REALTIME_API_KEY`.
   - Manually run **shared Live secret** (`shared-live-secret.yml`) on main, leaving
     `overwrite=false`. It updates only `realtime_api_key` in `shared/secrets.enc` and
     commits ciphertext; the provider value and age key stay in memory over SSH stdin.
   - Deploy the selected org with a compatible image. Normal deploys create the shared
     Docker secret `realtime_api_key` only if absent, mount it only into core at the same
     target, and the entrypoint exports `HL_REALTIME_API_KEY`. New provisioning uses
     the same create-only policy for Live. Subsequent orgs need no manual key setup.
   No credential means the Live page shows setup guidance and refuses voice admission.
   Existing org-specific Live values remain stored but are ignored and are not rotated.
   The shared workflow never deploys or restarts the fleet. Saving the GitHub secret
   alone does not put it in containers. See [the full sequence](docs/shared-live-key-plan.md).
6. **Optional inbound phone verification** (Twilio) — set the non-secret wiring in
   `config.toml` (`HL_PHONE_VERIFICATION_ENABLED`, `HL_PHONE_PUBLIC_ORIGIN`, `HL_PHONE_NUMBER`,
   `HL_TWILIO_ACCOUNT_SID`, `HL_TWILIO_VERIFY_SERVICE_SID`; reference: `orgs/larry1`) and add
   `twilio_auth_token=...` inside the org's `sops` editor. The app
   fails closed at boot when the flag is on and the token is missing, so add the secret in the
   same commit as the flag. Then point the Twilio number's Voice webhook (HTTP POST) at
   `https://<org>.<domain>/api/phone/incoming`.
7. Per-org **code** branch only if this org needs different Python: `git checkout -b org/<org> main`
   in the code repo. Otherwise it runs `main`'s image.

## C. Deploy a code change

Push to `main` or `org/<org>` in the **code repo** → CI tests + isolation gate, builds
`…:<org>-<sha>`, dispatches hl-ops → rolling update + `/readyz` smoke. Watch
`docker service ps <org>_core`. **Rollback:** `bin/deploy.sh <org> …:<org>-<prev-sha>`.

### Webui releases (automatic)

Push to stevin-webui `main` → its `image` workflow builds `stevin-webui:main-<sha7>` and
dispatches `webui-release` here (`.github/workflows/webui-release.yml`). That workflow commits the
tag to `base.toml [fleet].webui_image`, then runs `bin/webui-rollout.sh` on the manager: every
provisioned org is redeployed at its **current** core image (only the sidecar changes), sandbox →
acme → the rest, stopping at the first org whose `/__webui/health` smoke fails. Orgs with
`webui = false` are skipped; orgs whose core does not yet serve `/api/login-options` stay on
Jinja pages until their core is upgraded (deploy.sh's gate). A dispatch superseded by a later
one (a burst, or a re-run of an old release) exits without pinning or rolling. **Rollback:** run the `webui release`
workflow by hand with an older `main-<sha7>`; the `orgs` input limits it to some orgs.

### Webui releases for one org (automatic)

Push to stevin-webui `org/<org>` → its `image` workflow runs the checks, builds
`stevin-webui:org-<org>-<sha7>` and dispatches `webui-org-release` here
(`.github/workflows/webui-org-release.yml`) with `{org, ref, sha, digest, run_id}`. That workflow
checks the sender, the source run and SHA, the image digest in GHCR, and that the org is
configured, provisioned and already running its sidecar. It then runs `bin/webui-org-rollout.sh`
on the manager, which swaps that one webui service's image and waits for `/__webui/health`, and
only after that commits the image **by digest** to `orgs/<org>/config.toml [deploy].webui_image`
(main never names an image that did not come up healthy). `base.toml`,
core and every other org are untouched; there is no fleet fallback, and a missing org is refused.
The manager runs from a per-run staging copy of that script and the one org's config, not
`~/hl-ops`; after a healthy swap it writes that one pin into `~/hl-ops` so a manual
`bin/deploy.sh` from there keeps it. A swap that lands but fails the health check is undone
(previous image put back) and nothing is committed. The run refuses to swap if the org's config
changed on main since it started, and after pinning it re-checks that no concurrent deploy put
the old image back (red `OVERWRITTEN`: re-run the release). Anything refused or failed is reported as
`NOT DEPLOYED`. A dispatch whose SHA is no longer the
branch head exits without pinning or rolling.

The pin survives fleet releases (`bin/webui-rollout.sh` keeps an org on its own
`webui_image`, and never moves a sidecar that is running an `org-<org>-` image). **Rollback:** revert on the org branch and push. **Back to the fleet image:**
delete the org's `webui_image` line (a config push, which redeploys that org).

One-time setup: `WEBUI_REPO_TOKEN` in the `production` environment (read-only Actions +
Contents on stevin-webui); optionally the repo variable `WEBUI_ORG_RELEASE_SENDERS`
(space-separated logins allowed to dispatch; defaults to the account behind stevin-webui's
`HLOPS_DISPATCH_TOKEN`).

### When the release changes the schema

`deploy.sh` asks the image what the migration would do (`hl db-plan`) and takes one of
three paths:

| plan | what happens |
|---|---|
| nothing pending | roll, exactly as before — no dump, no preflight |
| pending, compatible | `db-check` → dump → migrate → roll start-first |
| pending, `requires_downtime` | `db-check` → **scale to 0** → dump → migrate → roll with swarm's auto-rollback OFF |

A revision opts into the third path with `requires_downtime = True` at module level, and
it means what it says: the org is down for 2-4 minutes. Two things force it.

**Rollback stops being a safety net.** Reverting puts the previous image in front of a
schema that has already migrated past it — an org in a combination that cannot run at
all, which is worse than a roll that stopped. So that path pauses instead, and the way
out is forward (fix and redeploy) or `bin/db-restore.sh`.

**The quiesce comes BEFORE the dump, not after.** Scaling to zero first is what makes the
dump a restore point: under a rolling update the old task keeps writing while the
migration runs, so restoring that dump would silently discard exactly the writes made
during the window someone is worried about.

Before rolling such a release across the fleet: `bin/db-survey.sh all <candidate-image>`
(or the bot's `schema all`, which picks the newest main image for you) to see who is
where, then `bin/db-rehearse.sh <org>` — it migrates a copy
and diffs the result against a clean database. That diff is the only thing that catches a
migration which SUCCEEDS onto a wrong shape, which is how a store built by the retired
boot-DDL path reaches the right head carrying tables a later revision had removed.

## D. Edit config

- **Most edits (Tier A, live):** the web console at `<org>.<domain>` — connections, tool
  allowlists, RBAC. Immediate, no deploy.
- **Deploy config (Tier B):** edit `orgs/<org>/config.toml`, commit, push → hl-ops re-renders +
  redeploys (no rebuild).

### `[deploy]` keys

Everything under `[env]` becomes an `HL_*` env var; `[deploy]` instead steers how swarm places
and sizes the core. Each key has a fleet-wide default; the org only states what differs.

| key | default | what it does |
|---|---|---|
| `image_channel` | `"main"` | `"org"` marks an org running its own `org/<org>` code branch — `upgrade all` skips it |
| `node_role` | `[fleet].core_node_role` (`"worker"`) | `""` drops the constraint entirely (single-node swarm) |
| `node_hostname` | unset | pin to one box: "this org lives *there*" |
| `node_labels` | unset | require a node capability: `["landlock=true"]` → `node.labels.landlock==true` |
| `core_limit_mb` | `[fleet].core_limit_mb` (1280) | cgroup cap — exceed it and the kernel OOM-kills the container |
| `core_reserve_mb` | `[fleet].core_reserve_mb` (768) | what swarm's scheduler bin-packs on |
| `webui` | `[fleet].webui` (`true`) | stevin-webui console sidecar; `false` opts out (Jinja pages). A defaulted `true` waits for core ≥ main-a557b51 |
| `webui_image` | `[fleet].webui_image` | pin this org to its own webui build instead of the fleet's auto-released one |

Prefer `node_labels` over `node_hostname` when the requirement is a *capability*: a hostname pin
quietly becomes wrong the day the box is replaced, whereas a label follows the capability
(`docker node update --label-add landlock=true <node>`).

**The memory envelope.** Measured across the fleet on 2026-09-12: a core's steady anon memory
averages ~505 MiB, p90 ~645, busiest 658 — its heap grows with use and is not handed back. The
old 768 limit OOM-killed acme twice without CodeAct (core 603 MiB + nine parallel lark-cli, then
the core alone at 764). The default is sized to hold the worst core seen plus a lark-cli
fan-out plus a typical run_python child (`764 + 40 + 150 + 70 ≈ 1024`) with ~256 MiB to grow:
**1280 limit**. The **768 reservation** stays an honest number — just above p90 steady.

A run_python child that touches its whole `RLIMIT_AS` (512) on top of a busy core does not fit
any reasonable cap. The app handles that side: the child is the OOM killer's first choice
(`oom_score_adj=1000`), so the kernel kills the program rather than the bot. Details and the
revisit threshold live in `base.toml [fleet]`.

Raising `core_limit_mb` **requires** raising `core_reserve_mb` — `render.py` exits non-zero
otherwise. Swarm bin-packs on reservations and never looks at real usage, so an org with a
1536M limit still advertising 768M would get neighbours packed onto its node against a number
that understates it, and the node OOMs. That is exactly how #24 happened.

## E. Rotate a secret

Docker secrets are immutable. A first-time secret addition is created normally by the next
deploy. For an already-mounted per-org secret, `bin/secrets.sh` deliberately prints
`kept ... (in use — unchanged)` instead of pretending a rotation happened. Use a controlled
two-rollout rotation:

1. Put the replacement value in `orgs/<org>/secrets.enc` with `sops`, then commit it.
   Without a local age key, use the **org secret** workflow instead: store the value as the
   repo Actions secret `<ORG>_<KEY>` (e.g. `LARRY1_TWILIO_AUTH_TOKEN`), then
   dispatch `org-secret.yml` with `org`, `key`, `source=<ORG>_<KEY>` (and `overwrite` for a
   rotation). It re-encrypts on the manager and commits ciphertext only; run `deploy` for the
   org afterwards (a bot-token push does not trigger it) so `secrets.sh` materializes the
   docker secret. Delete the Actions secret once the value is in `secrets.enc`.
2. On the manager, detach the old secret:
   `docker service update --secret-rm <org>_<key> <org>_core`.
3. Run `bin/deploy.sh <org> <current-image>`. The script can now remove and recreate the
   Docker secret, then remount it during the stack update.

Shared Live is an exception: both provisioning and normal deploys are **create-only** for
`realtime_api_key`, even when the existing Docker secret is unused. To save a replacement,
update GitHub Repository Secret `REALTIME_API_KEY` and manually run **shared Live secret**
with `overwrite=true`. This updates ciphertext only; it does **not** rotate the Docker
secret or any running container. The existing Docker secret is never replaced; the new
value reaches containers under a new versioned name, one org at a time:

1. Pick a name `realtime_api_key_<version>` (e.g. `realtime_api_key_20261212`).
2. Set `live_secret = "<name>"` under `[deploy]` in one org's `config.toml` and merge.
   That org's deploy creates the secret from the current ciphertext (create-only, like the
   bare name) and mounts it on the same in-container file. Place a Live call to check it.
3. Repeat per org, or set `live_secret` under `[fleet]` in `base.toml` so every org moves
   on its next deploy. Removing the line puts an org back on the previous secret.
4. Once no service mounts the old secret, remove it on the manager with `docker secret rm`.

A versioned name is bound to the ciphertext at the time it is first created; a later
replacement needs a new name.
The legacy org-secret workflow can still store org Live values, but they are ignored.

For a compromised shared Live key, revoke it at the provider first. To disable browser
Live for an org, set `HL_WEB_LIVE_ENABLED = "false"` and deploy that org. Telephone Live
has its own switch. Deleting or blanking ciphertext does not detach an existing secret.
Rotating `jwt_secret` invalidates live sessions (expected).

## F. Day-2

- **Readiness:** `curl …/readyz`; `docker service ls` / `docker service ps <org>_*`.
- **Logs:** `docker service logs -f <org>_core`.
- **"The bot ignores images":** first check the Feishu app has the message-resource-download
  scope (§B step 4) — without it the download fails and the image silently stays a text
  handle. Then check `HL_RESPONSES_MODEL` still resolves to a vision-capable card
  (`deepseek-flash`, or the `-vision-` rollback id): an org-level rollback to the
  text-only `deepseek-v4-flash` in `orgs/<org>/config.toml` turns images off with it
  (`base.toml` explains the pin).
- **Memory history maintenance:** run the `memory-scope` Actions workflow. `audit` reports
  content-free `__org__` and rolling-summary review queues; `dry-run` reports USER-scope
  migration counts. Both are read-only. The workflow launches a private, one-shot Swarm
  task on the org's current image and removes its maintenance stack after printing counts.
  `apply` requires `APPLY <org>` and `rollback` requires `ROLLBACK <org>`; review the
  dry-run report before either mutation.
- **Offboard:** bot `delete <org>` (§G), or by hand `bin/deprovision.sh <org>` (stack +
  `<org>_*` secrets/configs + `DROP DATABASE hl_<org>` + role) then `git rm -r orgs/<org>`.
  Wildcard DNS unchanged.

## G. Fleet bot (one-click onboarding + upgrades)

An always-on Slack bot (`bot/`, one small Swarm service on the manager) that fronts the
scripts above for the internal ops team. It is its own single-workspace Slack app on
Socket Mode — one outbound WebSocket, no inbound port — and has nothing to do with the
tenant bots or an org's own chat connection. Mutating commands (ops channel only,
operator allowlist, every action behind a confirm card):

- `deploy <org> <admin_email> [repo] [image]` — full §B onboarding: generates
  `orgs/<org>/` (fresh sops-encrypted secrets), commits + pushes it (`[skip ci]`, the
  commit names the requester — that push IS the audit trail), runs `bin/provision.sh`
  with a live progress card, then DMs the admin password to the requester exactly once
  (their 1:1 DM with the bot, never the channel) and posts the console URL. The org
  connects its own Feishu app afterwards from the console ("Connect Feishu") — the bot
  never touches org Feishu creds.
- `retry <org>` — re-run provisioning after a failure (provision.sh is idempotent).
- `redeploy <org>` — rolling redeploy at the org's current image (config pickup).
- `upgrade <org>|all` — roll org(s) onto the newest shared `main-<sha>` image (built by
  the code repo on every main push; building and rolling out are deliberately separate).
  `upgrade all` skips orgs with `[deploy].image_channel = "org"` (custom code branch)
  and stops on the first failed smoke. The confirm card runs `bin/db-inspect.sh` per org
  first, so it says what the release does to each database — how many revisions are
  pending, and whether any of them needs downtime — before anyone taps. `upgrade all`
  **refuses** a release that needs downtime (fourteen sequential outages behind one tap
  is not a fleet operation); do those one at a time, or `upgrade all anyway`.
- `rehearse <org> [image]` — migrate a COPY of the org's database and diff the result
  against a clean one. Touches no live data. The check to run before a schema release.
- `backup <org>` / `backups <org>` — dump on demand; list the dumps (newest first).
  Deploys that migrate take their own dump first, so this is for everything else.
- `restore <org> <dump>` — reload from a dump. Destructive and typed like `delete`: the
  warning card names the timestamp and says plainly that every write after it is
  discarded, then the operator types `restore <org> <dump> confirm` within 5 min.
- `delete <org>` — offboard: warning card lists the footprint, then the operator must
  *type* `delete <org> confirm` within 5 min (no button — a stray tap can't destroy an
  org). Runs `bin/deprovision.sh` (stack → secrets/configs → database + role), then
  removes `orgs/<org>` with an audit commit. External leftovers (Stripe subscription,
  the org's Feishu app, Langfuse traces) are listed as manual reminders.

Read-only observability commands (`bot/fleet_status.py` — no confirm card, no mutation
lock; also usable in a **DM** from an allowlisted operator, since reads need no peer
audit — the bot log still records who ran what):

- `ls` (alias `list`) — fleet overview card: every org with image channel, deployed
  `main-<sha>` tag, per-service replicas, `/readyz` state, and an ⬆️ marker when a
  newer main image exists in GHCR. Shared services (traefik, embedder, fleetbot) in the
  footer.
- `status <org>` — one org in detail: tasks with node + state, recent failed tasks with
  their errors, image, health, console URL.
- `stats` — per swarm node (capacity, role, task placement, live cpu/mem), host
  load/memory/disk (`/proc`, host-wide), per-stack container cpu/mem+limit, docker disk.
  Node capacity + placement come from the manager; live cpu/mem for **worker** nodes is
  opt-in (needs the node ssh key — see the trust-model note). Without it, workers still
  show capacity + placement and live stats are manager-local.
- `schema [org|all]` — where each org's schema stands: applied revision, how many
  revisions are pending, whether any needs downtime, whether the store is AHEAD of the
  baseline, and whether the org still runs a pre-cutover image whose boot writes schema.
- `backups <org>` — the dumps on disk with age and size; these are `restore`'s ids.
- `logs <org> [lines]` — tail the org core's logs (≤200 lines, truncated to card
  size). Note logs can contain org data; treat DMs accordingly.

**Fleet image policy:** all orgs run the same `main-<sha>` image. A per-org `org/<org>`
code branch (and its `<org>-<sha>` image) is the escape hatch only; mark such orgs
`image_channel = "org"` in their config.toml.

**Talking to it:** in the ops channel, mention it first (`@fleetbot upgrade acme`) —
it ignores channel chatter and edits. `/fleet <command> [args]` is the same registry
behind one slash command, there for discovery; because nobody else sees a slash command
being typed, the bot first posts who ran which command — never the typed arguments,
which could be a mis-pasted secret; the cards that follow name the org once it has been
validated — and a mutation that cannot be announced does not run. In the bot's own DM (App Home → Messages) the mention is not needed.

**Setup (one-time):**
1. Create the Slack app from `bot/slack-manifest.yml` in the ops workspace (Socket
   Mode, so no request URL and no inbound port). Scopes are `app_mentions:read`,
   `im:history`, `chat:write`, `im:write`, `commands` — no channel history, no admin
   scopes, no user token.
2. Generate an app-level token with `connections:write` (`xapp-…`), install the app
   and copy the bot token (`xoxb-…`). Put both in `bot/secrets.enc`
   (`bot/secrets.example.env` → sops) as `fleetbot_slack_app_token` /
   `fleetbot_slack_bot_token`.
3. Invite the bot to the one **private, non-shared** ops channel.
4. Fill the `EDIT` fields in `bot/stack.yml` with **ids, not names**:
   `FLEETBOT_SLACK_TEAM_ID` (T…), `FLEETBOT_OPS_CHANNEL_ID` (C…, from the channel's
   "About" panel) and `FLEETBOT_ALLOWED_USER_IDS` (each operator's member id, U…, from
   their profile → "Copy member ID"). Verify each operator in person; a display name
   is not an identity.
5. Create an hl-ops write deploy key; on the manager: `bin/secrets.sh bot`, build
   `bot/Dockerfile`, `docker stack deploy -c bot/stack.yml fleetbot`. Set
   `FLEETBOT_DRY_RUN=1` for a no-mutation rehearsal first — but never with
   `FLEETBOT_SIGNUP_API` pointed at production: the signup loop still records card
   postings and acknowledges outgoing mail in dry-run.

The bot refuses to start if any id is missing or misshapen, if a token is of the wrong
kind, or if the bot token belongs to a different workspace than `FLEETBOT_SLACK_TEAM_ID`.

**Trust model:** the bot container concentrates fleet powers (docker socket, age key,
PG admin URL) — the direct-exec design decision. The gates (this workspace AND the ops
channel AND the operator allowlist) are therefore load-bearing and are checked on every
mention, DM, slash command and button tap, before a confirm is consumed; keep the
operator list short and the image patched. The only relaxation is read-only commands in
an operator's 1:1 DM with the bot — still allowlist-gated, never mutating. Group DMs,
other channels, externally shared channels, other bots and edited messages are refused.
Bootstrap admin credentials go only to the requesting operator's 1:1 DM, opened by the
bot; if that DM cannot be delivered the ops channel is told so (without the secret) and
`retry <org>` re-sends them.

**Moving from Feishu (cutover, once):** the Feishu and Slack bots must never run at the
same time — two signup pollers would race.
1. *Pilot* with a test Slack app against fixtures or a disposable fleet: dummy secrets,
   separate storage, a fake signup API and mailbox. Check `help`/`ls`, a DM read, a
   denied DM mutation, a confirm, a typed `delete`, and a credentials DM.
2. *Switch:* freeze new mutations, let running jobs finish, note pending confirms and
   open signup ids. Stop the Feishu bot **before** deploying this one. Confirm cards
   from before the restart are dead and must be re-requested; signup requests are not —
   the store keeps them. Reviews whose card was posted to Feishu are listed once in the
   ops channel by id (`signup approve <id>` / `signup reject <id>`); nothing is
   reposted, re-timed or re-mailed. Smoke-test `help`/`status`, DM isolation and signup
   visibility, then run one approved canary operation before reopening fleet-wide writes.
3. *Roll back* on unexpected authorization, duplicate execution, a missed signup or
   mail, misdelivered credentials or sustained transport failure: stop the Slack bot
   first, reconcile git/Swarm state and signup/outbox records, then restore the pinned
   Feishu image and config (the last Feishu commit is the parent of this change) with a
   single poller. Decide Slack-era open reviews by id; do not replay operations. Keep
   `fleetbot_feishu_app_secret` in `bot/secrets.enc` until the observation window ends
   and operators sign off, then revoke the Feishu app's credentials.

**Per-worker stats (opt-in, multi-node only):** live cpu/mem on worker nodes needs the bot
to reach each worker's docker over SSH. Create a **dedicated** key (not the git deploy
key) whose pubkey sits in each worker's `hlops` `authorized_keys`, `docker secret create
fleetbot_node_ssh_key <key>`, then uncomment `fleetbot_node_ssh_key` (secret + mount) and
`FLEETBOT_NODE_SSH_USER` in `bot/stack.yml`. Cost to weigh: SSH into a worker as a
docker-group user is ≈root on that node — a real increase over the manager socket the bot
already holds. Mitigations built in: the dedicated restricted key, a TOFU-pinned
`known_hosts` on the `/opt/hl-fleet` volume, and per-node timeouts so an unreachable worker
degrades to a note and never hangs `stats`. Leave it disabled to keep `stats`
manager-local — capacity + task placement for every node still show without it.

**Self-serve registration (opt-in, #160):** customers request a workspace on
stevinhq.com/get-started (stevin-landing `functions/api`). The landing page stores requests
in Cloudflare D1; the bot polls it **outbound** every 15s (`bot/signup_flow.py`), so the
manager still takes no inbound traffic.
- **Review:** each email-verified request becomes an Approve/Reject card in the ops channel.
  The card shows the requested subdomain, its URL, the chat platform and Postgres capacity.
  It expires after 48h unreviewed; `signup reopen <id>` brings it back.
- **Approve:** pre-checks slug, Postgres budget, busy and image, then claims the request
  with a compare-and-swap on the store. It then runs the normal onboarding with the
  customer's email as admin and **no password DM**: the owner signs in by emailed code or
  Google. A restart, a stale card or a double tap cannot deploy twice.
- **Live:** once `/readyz` passes **and** a sign-in-able owner row exists, the request is
  marked ready, which queues the welcome email. A failed deploy tells ops and emails nobody;
  `retry <org>` finishes it.
- **Email:** the landing page renders every customer email; the bot only sends them, over
  `smtp.gmail.com:587` as `Stevin <noreply@stevinhq.com>`, reply-to support@. Credentials
  are the shared `smtp_google_*` secrets, decrypted from `shared/secrets.enc` with the age
  key, so there is no second copy. Dry-run bots log instead of sending.
- **Daily:** purge requests that were rejected or expired over 90 days ago, and run the idle
  check. An org with no `usage_events_local` activity for 30 days gets one "still using
  Stevin?" email to its owner plus an ops note. Nothing is deleted.
- **Commands:** `signups`; `signup approve <id> [slug]` (subdomain override);
  `signup reject <id>`; `signup reopen <id>`.
- **Enable:**
  1. Create the token: `docker secret create fleetbot_signup_token -`. Set its SHA-256
     (hex) as the Pages secret `OPS_API_TOKEN_SHA256`; Cloudflare keeps only the hash.
  2. `FLEETBOT_SIGNUP_API` and `fleetbot_signup_token` are in `bot/stack.yml`.
  3. Run `docker stack deploy -c bot/stack.yml fleetbot`.
  It has been on since 2026-11-02. Comment both out to turn it off.

---

## Config taxonomy (why each value lives where)

| | Shared (all orgs) | Unique (per org) |
|---|---|---|
| **Config** | `base.toml [env]` | `orgs/<org>/config.toml` (or Tier-A console) |
| **Secret** | `shared/secrets.enc` → bare docker secret | `orgs/<org>/secrets.enc` → `<org>_*` docker secret |

`jwt_secret` and `pg_password` **must be unique per org**. A shared JWT secret makes
tokens forgeable across orgs. Provider API keys (Live/DeepSeek/Composio/Langfuse/Exa) are
shared by decision; provider spend, rate limits and revocation are fleet-wide.
Live rendering selects only the bare `realtime_api_key`; legacy org values are retained
and ignored. Composio isolates by per-tenant MCP URL, not by key.
Exa is temporarily fleet-shared rather than isolated per org: every org inherits the shared
key, but an org-specific `exa_api_key` still wins when present, keeping the per-org migration
path open. To set the shared one, store the value as GitHub secret `SHARED_EXA_API_KEY`,
run the **shared secret** workflow with key `exa_api_key`, then run **rotate shared secret**
with the same key and mode `initial`; it creates/recreates the docker secret and rolls every
provisioned org once at its current image. Use mode `rotate` only for later value rotations.
Langfuse organization slicing is not a secret: render.py injects `LANGFUSE_TRACING_ENVIRONMENT=<org>` into every org service so Langfuse `environment` is the org dimension.


### Opt-in Ola single-runtime storage

For an org running the Ola API session runtime, set `[deploy].ola_runtime = true`,
`update_order = "stop-first"`, and an eligible `node_hostname`. The renderer rejects
missing placement or start-first updates, creates a stable `<org>_ola_runtime` named
volume, mounts it at `/app/data/ola-runtime`, and sets `HL_OLA_RUNTIME_LOCK_DIR`.
Updates and rollbacks stop the old process before starting its replacement. Keep
`image_channel = "org"` for a custom branch so fleet-wide shared-image upgrades do not
replace its runtime. Other orgs are unchanged unless they opt in.

The local volume and node pin are one contract: do not move the workload to another
node, remove the volume, or replace an active lock file while a previous runtime may
still execute. A node change needs explicit old-process termination and a controlled
storage migration; this is not distributed failover.

Set `HL_OLA_API_ENABLED = "true"` and the exact HTTPS `HL_PUBLIC_URL` in that org's env
to expose the human API-key page and authenticated REST/MCP. `HL_OLA_API_ACCEPTING =
"false"` drains new input while preserving reads and controls. Verify the requested
image/build and volume after deployment: `/readyz` alone also passes after a Swarm
rollback to a healthy old image. Human administrators create keys; deployment does not
provision members or issue credentials.
Steve config-only deployments preserve the exact running image reference, including its
digest, so applying this configuration cannot fall back to an unpinned image. Other orgs
retain their existing image-resolution behavior.
