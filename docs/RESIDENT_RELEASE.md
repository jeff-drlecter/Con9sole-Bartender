# Single-machine resident search (Beta)

## Scope

This Draft adds a second path inside the protected Fly release job. The same
Bot owns Discord, permissions, the channel lookup, SQLite, timers and replies.
Only an exact public menu alias can route to one of five existing searches.
The module package is declarative. It cannot install Python, change a command,
grant a role, change notification recipients or select a Discord destination.
Only numeric table slots reach the child. If a normal menu or game-channel
query would collide with an alias, validation rejects the package.

## Installation and authorization

Keep both switches off for the first review. Do not merge or change settings
as part of the experiment. After separate approval, use one ordinary idle
maintenance window for the initial image on the existing Machine with
`RESIDENT_SEARCH=1` in the Bot environment. This step can disconnect.
Confirm the image SHA, all nine checks, both private manual voice checks,
Gateway readiness and private menu operation. Before authorizing a feature
rollout, confirm Linux Machine Exec runs as root, the owner is UID 10001
and the existing Machine can prove memory headroom. No new listener on the
network, mount, Machine, token, remote code loader or polling service.

The feature path requires the exact repository and a positive GitHub
`GITHUB_REF_PROTECTED` signal. This does not establish a particular approval
or replace human review. Only after verifying that installation should the authorized operator set the
production Actions variable `RESIDENT_SEARCH` to `1` for the branch of the
workflow which accepts packages. The Bot switch and Actions switch are
independent. With the Actions switch off, pushes still use image deployment.
Do not merge an alias-only release expecting an uninterrupted switch until
both sides are ready. Keep the existing CI, independent review, authorization,
serial production lock and manual readiness procedures for every change.

## Delivery

Change only `releases/search.json` in a new reviewed commit. Schema 1 accepts
up to 16 exact aliases of 2–12 Han characters. For example an entry mapping
`相約開波` to `約局` opens the normal private search result for that path.
The checked-in initial dictionary is empty.

The planner reads the committed blob, not the working copy. It checks the
installed image, push predecessor and checked-out target, ancestry, the
entire intervening tree difference and file mode. A mixed package change
stops. Normal code changes and separately approved maintenance dispatches
use image deployment. An image includes the checked-in dictionary, so check
it before an image release, particularly after a failed feature rollout.

For eligible main pushes the workflow skips image build and replacement.
The preflight, persistent backup, plan fingerprint and second paired voice
veto still apply. The latter consumes the same one-use receipt immediately
before the feature Machine Exec call. The receiver checks the image, current
revision and target and rejects stale or repeated attempts. It refuses more
than 256 distinct attempts in one lifetime. Probes stage B while A remains
available. A serial handoff waits for the current pipe operation to finish.
The nine checks still verify the unchanged installed image. A separate
readback must match the active feature SHA. Record **both** SHAs.
GitHub's main SHA by itself is insufficient evidence of current behavior.
The existing emergency procedure can refuse a release when it requires the
installed image to equal the merge's first parent. Keep that veto. Reconcile
the image through ordinary approved maintenance before relying on it again.

## Failure and rollback

- Keep A on invalid data, memory pressure, failed staging or stale predecessor.
  Require 64 MiB available before and after staging on a bounded cgroup or
  small guest, and no swap in use. The isolated 216 MiB peak check is separate.
- Exit of the active worker drops it. A bad reply or a 200 ms pipe timeout on
  a lookup or health probe discards that worker and resolves on the prior
  worker, falling back to the baked dictionary if necessary. Keep at most the
  current and previous workers after staging. A third can overlap temporarily
  while the next version is being checked. No user action is retried.
- An uncertain control reply or failed post-check holds the job. Never infer
  rollback or deploy another image automatically. Inspect the installed image
  and the active revision before a separately approved recovery.
- This is volatile. Restart of the owner or the Machine loses hot packages and
  resets to the image dictionary. After automatic fallback or restart the next
  incremental push with a mismatched predecessor is refused. Reconcile the
  reviewed dictionary and use a separately approved full maintenance release.
  For complete withdrawal disable package selection before removing the
  receiver through ordinary maintenance. No database migration or data rewind.

## Evidence required

Run `python -m unittest discover -s tests -p 'test_resident_release.py'`
and `python scripts/verify.py all`. On a public standard GitHub runner the
PR-only trial runs with one CPU, 256 MiB, no swap, no external network and a
read-only filesystem. It exercises the real SDK menu and a separate local
delivery process. A local fixture socket substitutes for privileged Machine
Exec. A healthy switch must keep one Gateway connection, acknowledge every
heartbeat, handle a pre-opened form using the new version and preserve
existing routes. Both child exit and stall must restore A without missing or
duplicating a callback. Tests do not prove live Discord availability, remote
transport identity, effects of real caches, host availability or invoice totals.

Before a real switch check gross organization usage before credits including
storage, snapshots and transfer. Keep the US$4 alert and stop optional growth
there. Hold if the month including reserve cannot be projected strictly below
US$5. Alerts are not a hard cap. The trial provisions no Fly resources.
