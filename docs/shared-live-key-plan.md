# Shared Live provider key: integration plan

Status: implemented locally; uncommitted and not deployed. No real credential
document has been modified and the manual workflow has not been executed.

## Credential policy

One shared Live provider key is selected for all current and future organizations.
Legacy organization-specific values and Docker secrets are retained but ignored;
there is no org override or fallback. If the bare realtime_api_key Docker secret is
absent, omit the mount and keep the application's unconfigured state.

Keep exactly one realtime_api_key target per core container. Preserve only_targets
filtering for maintenance services. The application and entrypoint keep using the
existing HL_REALTIME_API_KEY setting; no second credential reader is needed.

## Safe persistence entry point

Add one manually dispatched workflow with a fixed GitHub Repository Secret source,
REALTIME_API_KEY. Its only writable scope is the realtime_api_key field in
shared/secrets.enc. No plaintext workflow input, arbitrary source name, arbitrary
shared field, or implicit credential overwrite is accepted.

Require a strict boolean overwrite option for replacing a different encrypted value.
Repeated writes of the same value preserve existing ciphertext. Preserve every other
shared field, including optional empty fields. Validate nonempty input and refuse
malformed scope, invalid field, SOPS failure or unexpected changed paths.

The existing organization workflow cannot be copied verbatim: it writes a plaintext
payload.json containing the provider value and age key on both the runner and manager.
The new workflow must stream sensitive input over SSH stdin and keep it in process
memory. Only code, public SOPS policy and encrypted documents may be temporary files.
Keep the manager-side Python compatible with Python 3.6 and redact failures by design.

## Deployment materialization

Add a narrowly scoped, create-only materialization operation for the shared Live key.
Invoke it during ordinary existing-organization deployment before enumerating actual
Docker secrets and rendering; verify initial provisioning follows the same policy.
Missing or empty optional shared configuration is a no-op, while SOPS failures must
not be swallowed. Create a Docker secret only when the selected field is configured
and the secret does not already exist. Handle an already-created secret safely if two
organization deployments reach first creation concurrently.

Do not invoke broad shared-secret reconciliation for each organization upgrade. The
new operation must never remove or recreate an existing Docker secret, including an
unused one, and must not touch another shared credential. Existing mounted secrets
are immutable: encrypted overwrite is storage only, not a completed live rotation.
Any rotation remains an explicit separate operation.

## Delivery sequence

```text
GitHub Repository Secret REALTIME_API_KEY
  -> manually dispatched shared Live workflow
  -> shared/secrets.enc ciphertext
  -> selected organization's normal deployment creates absent shared Docker secret
  -> one realtime_api_key target, shared source only; legacy org sources ignored
  -> HL_REALTIME_API_KEY
```

The workflow saves ciphertext only. It does not deploy, restart services, provision
or rotate live secrets, or claim every running organization has received the key.
First deploy the application that decouples browser Live from telephone configuration;
then inherit browser-default configuration through compatible organization upgrades.

## Bounded validation

- Shared only, organization only, both, neither; no duplicate target or secret value
  in rendered JSON/environment; preserve maintenance filtering.
- New provisioning and existing-org deployment both receive the shared credential.
- Fixed-field setter rejects invalid/empty input, preserves other values, refuses
  unauthorized overwrite, and is byte-idempotent for an unchanged value.
- Fake SOPS/Docker tests cover scoped create-only materialization, decryption failure,
  existing-secret preservation and first-creation races. No real credentials or fleet.
- Preserve organization setter and entrypoint behavior. Re-review these new security
  changes separately from the already-reviewed browser-Live decoupling.

Update README credential policy, shared/secrets.example.env and browser-Live docs with
the implementation. Remove earlier statements requiring every Live key to be unique;
jwt_secret and pg_password remain organization-specific.

## Authorization boundary

Code and documentation only. The owner has saved GitHub REALTIME_API_KEY;
its value is neither requested nor read by this implementation work. Do not edit any
encrypted credential document, execute the workflow, change live Docker secrets,
restart/deploy organizations or perform a paid voice session as part of this work.

## Operator sequence

1. Merge and release the matching application change that separates browser Live
   from telephone configuration. Do not deploy the new default with an older image.
2. Merge this ops change. GitHub Repository Secret REALTIME_API_KEY is already saved.
3. In hl-ops Actions, run **shared Live secret** once on main; leave overwrite false.
   Successful ciphertext-only save is not a deployment or Docker secret rotation.
4. Deploy acme first with the compatible application image. That normal deployment
   creates the shared Docker secret when absent and mounts it into acme core.
5. Future org onboarding and existing-org upgrades inherit the same shared key during
   their normal deployment, with no further manual key setup. Running orgs receive
   it only when deployed; no implicit fleet restart occurs.
6. For a future replacement, explicitly save new ciphertext with overwrite true and
   plan a separate Docker secret rotation. Normal deploys keep the existing object.

## Local validation

Focused renderer/credential/entrypoint/maintenance/deploy suite: 131 passed, one
known baseline mark12 placement assertion failed (also reproduced on clean main).
New Python files pass Ruff, shell scripts pass bash syntax checks, and helper syntax
parses as Python 3.6. Two independent reviews found no introduced P0/P1 in the shared
credential scope. Tests use fake SOPS/SSH/Docker; actual encryption/workflow/deployment
and provider voice acceptance remain unverified. No broad suite was repeated.
