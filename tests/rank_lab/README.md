# Private search ranking handoff, offline candidate

The image contains two fixed ordering choices in MenuSearchModal. It always starts
on A. Only the offline tests exercise B and override the hook for worker trials.
See [the bundled rollout boundary](../../docs/RESIDENT_RELEASE.md#bundled-private-search-ranking-draft).
No command, production handler for upgrades, release workflow, production storage
or deployment path is added. Tests use a throwaway data directory and local SDK
peer. Run from the repository root with the pinned dependencies and clean environment.

```sh
PYTHONPATH=tests python -B -m test_resident_rank
PYTHONPATH=tests python -B -m unittest test_rank_handoff_lab
PYTHONPATH=tests python -B -m rank_gateway_trial
```

For a separate Linux capacity acceptance, use the existing resident fixture container
constraints (non-root UID 10001, 1 CPU, 256 MiB, no swap, network none, read-only
root, tests mounted read-only) and run `rank_gateway_trial --limited` in it.
This refuses an unmatched cgroup. The 216 MiB peak gate, no OOM or throttle events
in memory.events, plus the separate 64 MiB deployment-time reserve still apply.
Mac process high-water marks do not establish either Linux limit. The resident
handoff PR workflow runs this trial in its own limited container.

## What changes

The immutable interpreter accepts at most 12 arithmetic instructions, stack depth
4 and a 64-byte program. A uses the original score. B computes score × 8 minus path
depth. Validation exhausts all 24 possible input symbols and preserves strict
priority between scores. No Python from the release is imported or executed.
Each child receives the approved program and only a counter and up to four numeric
symbols per request. The host independently checks the full permutation and keeps
the four original objects, access decisions and sole reply. A pending request cannot
advance to B after a late fault. A crashed or stalled worker is discarded on lookup.
If neither worker answers, the original local order applies. No resubmission.

## Publisher and recovery evidence

The audit covers one existing production push for the base image, never the
draft programs. Pass a trusted repository-scoped GitHub REST reader to
`publisher.audit` for an independent read of run 52839947607, the signed base
commit, deploy job and production deployment 8969558474 with its latest status.
It checks the account IDs, original and triggering actors, repository, workflow,
event, attempt, exact revision, job and deployment association. A different
target cannot inherit this evidence. The offline CI replay uses only a projection
of those public records and contradictory examples. It cannot authenticate a
caller, prove human approval or authorize a future push. No token is required
in the container. No live workflow or delivery path uses this trial.

Only two programs from jeff-drlecter/Con9sole-Bartender at commit
`d60d0158dd66693577ef829b0e6e84a7fa2806d5` are trusted by content.
The harness pins their repository, source commit, paths, SHA-256 digests, image
and predecessor independently of incoming data. A matching label alone is
insufficient. This does not authenticate a sender or authorize future versions.

The SDK trial uses a fresh, exclusive SQLite history per case. An attempt is
consumed before launch. Only a successful probe and committed promotion make a
version recoverable. A failed worker is retired before fallback. A restart
rebuilds only the surviving generations from fixed local files, checking their
bytes and probing them again. The original in-memory switch remains available
for stateless unit tests. A missing, inconsistent, incompatible or locked
history blocks recovery. No automatic reset or request replay is allowed.

The restored directory contains the entire history database. A different
directory retains a checkpoint (random installation ID, step and history
digest). The controller updates both files in one attached SQLite transaction,
using rollback journals and FULL synchronization. It checks both before starting
any worker. Older snapshots can have a valid internal checksum. The retained
checkpoint rejects them, including a snapshot from before a later rollback.
The fixture alone puts the current file back after each rejected restore.
Missing evidence requires reconciliation, never automatic initialization.

The unit suite abruptly exits the owner process before and after promotion
and immediately after recording rollback. The separate SDK trial restarts the
ranking controller while keeping the simulated Gateway connected. The database
is temporary. These are separate restore scopes on one test host. Restoring
both files together requires the additional trial below.

## Independent job checkpoint and signed deliveries

The issuer job signs the two exact, pinned test manifests separately using a
disposable OpenSSL P-256 key. The test binds repository, source commit, path,
image, predecessor, program digest, lab domain, actor, PR head, run and attempt.
The private key is deleted before launching any ranking process. Six invalid
deliveries must leave the journal unchanged. Signed histories use a distinct
policy, so the original unsigned controller cannot open them.

The issuer captures both SQLite files at A, B and the rollback to A. After
rollback the workflow passes the final step and digest, public key and run
context to a fresh job through a separate GitHub job output. The backup
contains only synthetic files and signatures. The receiver independently
checks its context and the latest checkpoint before starting any worker.
Each of the two older pairs must pass local consistency checks but fail the
external check. The latest pair must restore A with B still retired.

This is a single-run exercise using the CI control plane as the trusted
checkpoint source. It does not persist a production record across workflow
runs, authenticate a future production publisher, or tolerate rollback of
the control plane itself. A PR can change its own tests. Never reuse a PR
job output as production authorization. No real host backup, live remote
storage, Discord reconnect or production signing operation is involved.

The isolated child has an empty environment and a fixed executable and interpreter
path. It has no OS isolation from its own account. Never supply untrusted native
executables, scripts or a caller-selected path. No worker has a Discord connection.

One synthetic member's A request is already in the pipe when B arrives. Another
submits a pre-opened form after activation. Both search and receive exactly one
private answer with the original buttons. This exercises real SDK callbacks, not
Discord network acceptance. The two independent runs terminate or suspend the
fixture's own B child. Require rollback, a single gateway socket, matching ACKs,
no lost or duplicate responses, and the existing heartbeat and interaction limits.

To discard this trial, stop the fixture and drop its branch. There is no data
migration or production state to undo.
