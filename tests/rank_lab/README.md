# Private search ranking handoff, offline candidate

The application has one identity hook in MenuSearchModal. Only the trial binds it.
No command, production handler for upgrades, release workflow, production storage
or deployment path is added. Tests use a throwaway data directory and local SDK
peer. Run from the repository root with the pinned dependencies and clean environment.

```sh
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

## Recovery within one isolated trial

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

The unit suite abruptly exits the owner process before and after promotion
and immediately after recording rollback. The separate SDK trial restarts the
ranking controller while keeping the simulated Gateway connected. The database
is temporary. No survival across volume loss, full snapshot rollback, hostile
storage changes, host failure or a real Discord reconnect is claimed.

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
