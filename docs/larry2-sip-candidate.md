# Larry2 SIP candidate rollout

This preparation branch uses the existing deploy workflow with an explicit Larry2 mode.
The default workflow and other organizations remain on their existing paths. The branch
is not merged to main as part of candidate acceptance.

The operator supplies immutable candidate/current image digests and the complete build
SHA. The driver reads the actual Larry2 database coordinates, runs db-state/db-check with
read-only PostgreSQL transactions, and requires zero pending migrations and exact head.
No migrations, shared secret refresh, embedder rollout, blob provisioning, or other
service updates are performed. The default candidate mode is preflight.

An authorized deploy materializes only Larry2's signing secret and versioned entry shim,
then uses Docker's service-version CAS to change only Larry2's image, three SIP/Live
environment keys, the shim mount, and the new signing-secret mount. Existing service
settings, placement, resources, labels, ports, other mounts and other secrets are kept.
All other service versions are compared before/after the rollout.

Before any update, read-only aggregate queries require zero open tasks, pending approvals
and retryable outbox rows, plus enabled consent-bound automations. Larry2 then scales to
zero; actual task snapshots must establish termination before these queries repeat.
A manager-local read-only SwarmKit Watch stream over TLS on the private Unix socket acknowledges its subscription before
any update, retains terminal task evidence through reaping, and observes all node
transitions. Only allocator attachment/version/timestamp changes are tolerated;
node liveness, identity/spec changes, orphaning, stream loss and unconfirmed removals
refuse candidate start. After task snapshots, a CAS of the unchanged zero-replica spec supplies an ordered
service-event fence. The observer must receive that exact Service.Meta.Version
before accepting termination. Batch and follower Watch messages may omit their
commit Version; their task/node events are still processed.
The static Linux observer is built/tested without production secrets and fingerprinted
before execution. A temporary root container mounts only the socket file and observer
binary read-only (the non-secret executable alone is 0755 inside the private bundle);
its network is disabled, capabilities dropped and resources bounded.
This permits the Docker-authorized SSH operator to access the root-owned local socket
without changing host permissions. No manager package, service, port or worker access
is added; the invocation removes its own temporary container. This
closes the old-writer race before the new
runtime can recover historical work with changed semantics. Only then is the candidate
started at the original replica count. No record is settled, rewritten or discarded by
this check. Nonzero counts restore/retain the original service for ordinary resolution.

Failures and uncertain acknowledgements reconcile the actual spec and restore the
original Larry2 spec with another CAS. A concurrent external spec change is never
overwritten. Baseline recovery also advances the version to prevent a delayed original
write from subsequently installing the candidate.

Acceptance checks the public build/readyz and tests the real signature admission door:
unsigned empty JSON must return 401, correctly signed empty JSON must return 422 before
normalization/admission. It dispatches no call or tool and is not proof of carrier audio.
Real caller verification, SIP headers, bidirectional audio, delegation, and hangup remain
separate acceptance steps.

Signing keys, database passwords, age identity, service environments, signatures and
ciphertext never appear in logs. Payloads are private temporary files cleaned by traps.
