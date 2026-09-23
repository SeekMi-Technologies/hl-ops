# X/Y test release preparation

X and Y use their organization image channels and stop-first updates and rollbacks.
The current preparation keeps both environments in record mode. Activation follows
application review, matching deployed builds, configuration and readiness checks.

An optional per-organization participation credential uses the existing encrypted
secret, Docker secret and entrypoint path. Its value never enters the rendered stack
environment. Missing optional secrets remain unattached; application startup owns
validation when an enabled capability requires a credential.

Release one environment at a time. Confirm no deployment is already running for that
environment, then use the existing deployment workflow. Record the old image, new
image, old task stop time, new task start time, build and readiness. A replica count
of one alone does not prove that old and new processes never overlapped.

The config-push workflow selects one changed organization. When a preparation PR
changes both X and Y, verify its selected target and deploy the other explicitly
through the existing workflow; do not infer that both were updated.

Public progress and PR descriptions use only X/Y labels and report user-visible
behavior and validation. They do not disclose implementation identities or compare
internal mechanisms. Announce test availability only after both environments pass
runtime checks. Test feedback and human acceptance remain separate evidence.
