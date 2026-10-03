# Larry Live Mem0 experiments

## Approved scope

Use the fixed, already deployed Larry Live baseline `7813a3573393c2caf71923cd031c9d3245a05b27`.
Apply the existing memory hygiene patch from fork PR 15 without redesigning voice or memory.
The first candidate retains mem0ai 2.0.11. The second stacks fork PR 16: mem0ai 2.2.1 and
its supported update text keyword, with the corresponding existing test adjustment.
The ordinary main-based fork heads do not contain browser Live and cannot meet this requirement.

The source changes remain confined to app wiring, Settings, memory extraction/search,
reconciliation validation, the interactive reply-write guard, and their existing memory tests.
The dependency variant additionally changes the constraints pin and mutation test signature.

## Deployment and isolation

Create two independent experimental orgs through the existing fleet operator modules.
Each has its own database, database role, JWT and generated administrator credential.
Both enable durable extraction, disable commander reply writes and retain shadow reconciliation.
Both use the custom image channel and stop-first replacement required by the runtime lease.
Browser Live retains the existing verification/phone-bridge configuration its admission requires;
the existing inbound telephone routing is not changed. Feishu is connected per new org.
Do not copy historical memories, migrate an existing database or roll another org.
Do not merge the experiment code into main or modify the two original fork PRs.

## Validation

Run the existing memory/runtime tests for both dependency sets, the unchanged Live/phone suites,
and the full repository quality gates including fail-closed and isolation coverage.
Require independent adversarial correctness and contract reviews under rulebook R6.1.
Before provisioning, verify the immutable image digest, full build SHA and installed mem0 version.
After provisioning, verify scoped database identity, readiness, public build identity,
administrator bootstrap, authenticated browser Live and the per-org Feishu connection.
Deployment health alone is not real microphone acceptance; keep those evidence levels distinct.

## Rollback and rejected alternatives

A failed build does not deploy. A failed provisioning affects only the new experiment org.
The existing Larry baseline and fleet images are not upgraded as part of this work.
Reject merely setting a Live flag on the main-based fork commits: they have no Live implementation.
Reject copying another org's encrypted secrets wholesale: JWT and database secrets must be unique.
Reject turning reconciliation to apply or cleaning historical memories within this deployment.
