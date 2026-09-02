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
   Cloudflare *.hl.<domain> ─▶ Traefik (wildcard cert) ─▶ Host(`acme.hl.<domain>`) ─▶ core:8080
        shared Postgres: db hl_acme   ·   shared pgvector: hl_mem_acme
```

## Layout

```
base.toml               shared non-secret config + [fleet].domain / registry   (EDIT domain!)
.sops.yaml              SOPS age recipient rule                                 (EDIT recipient)
shared/secrets.enc      fleet-wide secrets (DeepSeek/Composio/Langfuse)         (from *.example)
orgs/<org>/config.toml  per-org non-secret config
orgs/<org>/secrets.enc  per-org secrets (jwt, pg pw, admin, optional Realtime)   (from *.example)
traefik/stack.yml       the one-time ingress stack (+ dynamic.yml wildcard cert)
bin/render.py           authoritative stack generator (base+org → JSON compose)
                        computes LANGFUSE_TRACING_ENVIRONMENT=<org> for native Langfuse slicing
bin/hl-entry.sh         container entrypoint: secret files → HL_* env, then exec argv
bin/secrets.sh          SOPS → docker secrets (shared | org)
bin/embedder.sh         shared embedder sidecar ensure/update (idempotent)
bin/deploy.sh           routine rolling (re)deploy of one org + /readyz smoke
bin/provision.sh        onboard one org (DB + role + secrets + schema + deploy + admin)
bin/_pgenv.sh           sourced: HL_PG_* out of the rendered spec + the pg client image
bin/db-inspect.sh       one org's schema state as KEY=VALUE (what the bot's cards read);
                        takes a CANDIDATE image, so an org on an older tag can still be
                        asked what deploying the new one would do to it
bin/db-survey.sh        the same for the whole fleet, as a table
bin/db-backup.sh        pg_dump one org (deploy.sh runs it before any migration)
bin/db-restore.sh       reload one org from a dump — destructive, operator-only
bin/db-rehearse.sh      migrate a COPY and diff it against a clean database
bot/                    fleet-admin Feishu bot: one-click onboarding + upgrades (see §G)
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
3. **Cloudflare** — DNS `*.hl.<domain>` → manager ingress IP, **proxied**, SSL **Full**. Create a
   Cloudflare **Origin CA** wildcard cert for `*.hl.<domain>`.
   `docker secret create hl_wildcard_cert origin-cert.pem` and `… hl_wildcard_key origin-key.pem`.
4. **Traefik** — `docker stack deploy -c traefik/stack.yml traefik`; hit `https://x.hl.<domain>`
   → Traefik 404 proves routing + TLS.
5. **Shared datastores** — stand up the shared Postgres + pgvector; note host/port.
6. **Shared embedder** — `bin/deploy.sh` calls `bin/embedder.sh <image>` automatically. It creates/updates the fleet-wide `embedder` Swarm service on `hl-data`; org cores use `HL_EMBEDDING_BASE_URL=http://embedder:8100/v1`. Set `HL_EMBEDDER_NODE_HOSTNAME` if it should run somewhere other than the manager running the command.
7. **Keys** — `age-keygen -o age.key`; put the PUBLIC recipient in `.sops.yaml`, the PRIVATE key
   in the `production` GitHub Environment secret `SOPS_AGE_KEY`.
8. **Shared secrets** — fill `shared/secrets.example.env` → `sops --encrypt … > shared/secrets.enc`;
   `bin/secrets.sh shared` (or let the first provision do it).
9. **CI** — set `production` env secrets on hl-ops (`SSH_HOST/USER/KEY`, `SOPS_AGE_KEY`,
   `GHCR_USER/TOKEN`); set `HLOPS_DISPATCH_TOKEN` on the code repo (its
   `.github/workflows/deploy.yml` is already in place — the dispatch step stays inert until
   that token exists).

## B. Onboard a new org (~10 min of human input)

> **Preferred path:** `deploy <org> <admin_email>` in the fleet-bot ops chat does all of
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
4. **Verify + connect** — `curl https://<org>.hl.<domain>/readyz` → 200; log into the console;
   **Connect Feishu** (the link opens Feishu's page — create or pick an app; the bot comes online
   with no restart), plus Composio/GitHub/Notion — all Tier A live config.
   While on Feishu's app page, grant the **message resource download** scope (`im:resource`).
   Audio transcription refuses without it and says so with a console link; images just quietly
   stay text handles, so this is the step that keeps "the bot ignores my screenshots" from
   being a mystery later.
5. **Optional Realtime voice** — use a project-scoped OpenAI API key that belongs only to
   this org. Never send it through the fleet-bot chat or put it in `config.toml`:
   ```
   SOPS_AGE_KEY_FILE=/secure/path/age.key sops orgs/<org>/secrets.enc
   # Add inside the decrypted editor buffer:
   realtime_api_key=sk-...
   ```
   Save and commit only the SOPS ciphertext. The next deploy creates
   `<org>_realtime_api_key`, mounts it only into the core, and exports it there as
   `HL_REALTIME_API_KEY`. Leaving the field empty keeps session creation disabled.
6. Per-org **code** branch only if this org needs different Python: `git checkout -b org/<org> main`
   in the code repo. Otherwise it runs `main`'s image.

## C. Deploy a code change

Push to `main` or `org/<org>` in the **code repo** → CI tests + isolation gate, builds
`…:<org>-<sha>`, dispatches hl-ops → rolling update + `/readyz` smoke. Watch
`docker service ps <org>_core`. **Rollback:** `bin/deploy.sh <org> …:<org>-<prev-sha>`.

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

### One-store legacy baseline convergence

`AHEAD OF BASELINE` is a decision gate, not a retryable deploy error. If inspection shows
that an unversioned boot-DDL store is the baseline shape plus a known, later table set:

1. Run **manager diagnostics** with `rehearse_org`, the exact candidate image,
   `baseline_allow_ahead=true`, and the exact sorted `expected_ahead_tables` printed by
   `db-check`. The rehearsal backs up the live store, restores it into a disposable DB,
   applies the one-run Alembic exception there, checks protected row counts, and compares
   columns, constraints, and indexes with a virgin head database.
2. Read the result. `IDENTICAL` plus unchanged protected row counts is required; a failed
   or different rehearsal authorizes nothing.
3. Run **deploy** for that same org/image with the same boolean and exact table list. The
   script binds the exception to the org, re-checks the live catalog before mutation,
   scales the org to zero, takes a fresh backup, runs the one-invocation exception, checks
   `db-heads` and `db-check`, then rolls with auto-rollback disabled.

The default remains fail-closed. Never set these inputs on a fleet/config push, never use
an approximate table list, and never substitute database deletion for this path without a
separate data-retention decision.

## D. Edit config

- **Most edits (Tier A, live):** the web console at `<org>.hl.<domain>` — connections, tool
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
| `core_limit_mb` | `[fleet].core_limit_mb` (768) | cgroup cap — exceed it and the kernel OOM-kills the container |
| `core_reserve_mb` | `[fleet].core_reserve_mb` (640) | what swarm's scheduler bin-packs on |

Prefer `node_labels` over `node_hostname` when the requirement is a *capability*: a hostname pin
quietly becomes wrong the day the box is replaced, whereas a label follows the capability
(`docker node update --label-add landlock=true <node>`).

**The memory envelope.** A core measures 364–530 MiB resident and peaks around 535, so the
default 768/640 is generous. An org needs more only when it runs something that *reserves*
address space — today that means CodeAct with matplotlib, where `[code_exec] mem_mb` is an
`RLIMIT_AS` ceiling rather than an RSS measurement (a chart peaks at ~70 MiB RSS but needs a
512 MiB address-space limit). A program may still touch its whole limit, so the core's cap has
to clear `core + mem_mb`: `340 + 512 = 852`, which a 768M org cannot host.

Raising `core_limit_mb` **requires** raising `core_reserve_mb` — `render.py` exits non-zero
otherwise. Swarm bin-packs on reservations and never looks at real usage, so an org with a
1280M limit still advertising 640M would get neighbours packed onto its node against a number
that understates it, and the node OOMs. That is exactly how #24 happened.

## E. Rotate a secret

Docker secrets are immutable. A first-time secret addition is created normally by the next
deploy. For an already-mounted per-org secret, `bin/secrets.sh` deliberately prints
`kept ... (in use — unchanged)` instead of pretending a rotation happened. Use a controlled
two-rollout rotation:

1. Put the replacement value in `orgs/<org>/secrets.enc` with `sops`, then commit it.
2. On the manager, detach the old secret:
   `docker service update --secret-rm <org>_<key> <org>_core`.
3. Run `bin/deploy.sh <org> <current-image>`. The script can now remove and recreate the
   Docker secret, then remount it during the stack update.

For a compromised Realtime key, revoke it in the OpenAI project first. To remove Realtime
entirely, leave `realtime_api_key=` empty in the encrypted file, detach it as above, remove
the now-unused Docker secret with `docker secret rm <org>_realtime_api_key`, then redeploy.
Rotating `jwt_secret` invalidates live sessions (expected).

## F. Day-2

- **Readiness:** `curl …/readyz`; `docker service ls` / `docker service ps <org>_*`.
- **Logs:** `docker service logs -f <org>_core`.
- **"The bot ignores images":** first check the Feishu app has the message-resource-download
  scope (§B step 4) — without it the download fails and the image silently stays a text
  handle. Then check `HL_RESPONSES_MODEL` still contains `vision`: that name is the whole on
  switch, so an org-level rollback in `orgs/<org>/config.toml` turns images off with it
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

An always-on Feishu bot (`bot/`, one small Swarm service on the manager) that fronts the
scripts above for the internal ops team. Mutating commands (ops group chat only, operator
allowlist, every action behind a confirm card):

- `deploy <org> <admin_email> [repo] [image]` — full §B onboarding: generates
  `orgs/<org>/` (fresh sops-encrypted secrets), commits + pushes it (`[skip ci]`, the
  commit names the requester — that push IS the audit trail), runs `bin/provision.sh`
  with a live progress card, then posts the console URL and DMs the admin password to
  the requester exactly once. The org connects its own Feishu app afterwards from the
  console ("Connect Feishu") — the bot never touches org Feishu creds.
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

**Setup (one-time):** create the internal fleet-admin Feishu app (bot capability,
`im:message` send/receive, long-connection events); create an hl-ops write deploy key;
fill `bot/secrets.example.env` → `bot/secrets.enc` (sops); on the manager:
`bin/secrets.sh bot`, build `bot/Dockerfile`, edit the `EDIT` fields in `bot/stack.yml`,
`docker stack deploy -c bot/stack.yml fleetbot`. Set `FLEETBOT_DRY_RUN=1` for a full
no-mutation rehearsal first.

**Trust model:** the bot container concentrates fleet powers (docker socket, age key,
PG admin URL) — the direct-exec design decision. The two authz gates (ops chat AND
allowlist) are therefore load-bearing; keep the operator list short and the image patched.
The only relaxation is read-only commands in DMs — still allowlist-gated, never mutating.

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

---

## Config taxonomy (why each value lives where)

| | Shared (all orgs) | Unique (per org) |
|---|---|---|
| **Config** | `base.toml [env]` | `orgs/<org>/config.toml` (or Tier-A console) |
| **Secret** | `shared/secrets.enc` → bare docker secret | `orgs/<org>/secrets.enc` → `<org>_*` docker secret |

`jwt_secret`, `pg_password`, and `realtime_api_key` **must be unique per org**. A shared JWT
secret makes tokens forgeable across orgs; a shared Realtime key couples spend, rate limits,
and revocation across customers. Platform API keys (DeepSeek/Composio/Langfuse) are shared by
decision — Composio isolates by per-tenant MCP URL, not by key.
Langfuse organization slicing is not a secret: render.py injects `LANGFUSE_TRACING_ENVIRONMENT=<org>` into every org service so Langfuse `environment` is the org dimension.
