# Single-machine resident features (Beta)

## Scope

This Draft adds a second path inside the protected Fly release job. The same
Bot owns Discord, permissions, the channel lookup, SQLite, timers and replies.
Each release updates one of four reviewed features. Only an exact public
menu alias can route to one of five existing searches.
The module package is declarative. It cannot install Python, change a command,
grant a role, change notification recipients or select a Discord destination.
Only numeric entries, slots and request counters reach the child. If a normal menu or game-channel
query would collide with an alias, validation rejects the package.

## Installation and authorization

The initial image release sets the Bot-side `RESIDENT_SEARCH=1` in the
reviewed Fly configuration. Leave the separate Actions variable unset or
off throughout this approved idle maintenance window. Startup binds the
local receiver with the baked settings and no feature worker. This first
image replacement can disconnect. Confirm the installed environment and
read back the image and active revision before any subsequent package.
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
Do not merge a feature-only release expecting an uninterrupted switch until
both sides are ready. Keep the existing CI, independent review, authorization,
serial production lock and manual readiness procedures for every change.

## Delivery

Change exactly one of these files in a reviewed commit. The initial presets
select the original layouts and an empty dictionary.

| File under releases/ | Example contents | Effect on next render |
| --- | --- | --- |
| search.json | `{"schema":1,"aliases":{"相約開波":"約局"}}` | Up to 16 exact aliases of 2–12 Han characters |
| tonight.json | `{"schema":1,"mode":"soonest"}` | Order private Tonight results by start time and ID before pagination |
| club.json | `{"schema":1,"mode":"mine_first"}` | Move My Plans to the front of the private club panel |
| bar.json | `{"schema":1,"mode":"tonight_first"}` | Move Tonight to the front of private /menu |

Select `standard` to restore the original behavior of a preset. The public
card stays unchanged. Existing buttons retain their handlers. A refreshed
page can reflect a different ordering. Source and eligibility checks for
Tonight and the club panel stay in the Bot after the policy lookup.

### Private Tonight row layout

Install the supporting image once with unchanged release files. On that
image, a later single-file change to `releases/tonight.json` may specify
a layout independently of the existing row sort. To show free places first
while keeping the regular sort, use the following reviewed file content.

```json
{"schema":1,"mode":"standard","layout":["places","time","mode","tags"]}
```

Each block occurs exactly once. The default is time and headcount, places,
game mode and status, then tags and platform. The original-card link always
comes last. The Bot still checks the viewer and the source on each request
and renders the existing values. The layout accepts no copy, IDs or links.
No public card is edited. The next private request or refresh uses the new
layout. To revert, restore the previous file with a new reviewed commit.
Omitting layout and stating the default explicitly are equivalent.

Wire values 0 and 1 keep the previous layouts. Slot 1 alone accepts 0–47
for the two sorts and 24 permutations. Older images reject nondefault
layouts. Restore the previous compatible file before reverting the image.
The active setting remains in memory only and a cold start returns to the
baked file. Keep the image and active version receipts separate.

### Private bar copy, button focus and Tonight page size (Beta)

Install the compatible image first with both release files unchanged. This
one-time step can disconnect the Gateway. Future reviewed pushes may change
one file at a time. Leave the other file at its verified active revision.

For example, in `releases/bar.json`:

```json
{"schema":1,"mode":"room_first","copy":"guide","highlight":"tempvc"}
```

The private bar reads all three choices together. Its required `mode` is
`standard`, `tonight_first` or `room_first`. Optional `copy` selects the
original text (`standard`), a shorter hint (`compact`) or original-card
signup directions (`guide`). The image supplies the localized copy and the
warning that viewing does not sign up or notify teammates. Optional
`highlight` keeps the existing colors (`standard`) or emphasizes one of
`squad_plans`, `tempvc`, `tonight` on row one. Every action retains its
original ID and permission checks. Public and persistent menus do not opt in.

In a separate release, `releases/tonight.json` accepts an optional integer
`page_size` of 5 or 10 (default). For example:

```json
{"schema":1,"mode":"standard","page_size":5}
```

Each new page rechecks visibility and eligibility before slicing. Using old
page controls after a size or sort change returns to page one with a notice
when results exist. A layout-only change keeps the page. Other lists keep ten.

The numeric worker preserves existing indices and adds 48 five-row Tonight
choices and 34 private bar choices. An older receiver rejects the new keys.
Before rolling the image back, restore the old files using separate reviewed
changes, verify each active revision and reconcile any automatic fallback
with the deployment record. Even explicit optional defaults must be removed
for older images. For a planned return to the original menu and list, each
original file contains `{"schema":1,"mode":"standard"}`.

### Snapshot validation

The planner packages all four committed settings in one schema 2 envelope.
Install the matching image before enabling delivery. Each release has one
predecessor and one target SHA for the whole snapshot. The receiver checks
that exactly one setting changes. Serialize releases and revalidate each
successor. Behavior outside the table still requires an image release.

All image paths also validate the four committed files before selecting a
route. A rejected preset must be corrected before an unrelated image release.
The full test suite exercises the actual startup loader even with switches off.

The planner reads committed blobs only. It checks the
installed image, push predecessor and checked-out target, ancestry, the
entire intervening tree difference and file mode. Mixed, unknown and formatting-only
package changes stop. Normal code changes and separately approved maintenance dispatches
use image deployment. An image includes all settings, so check
them before an image release, particularly after a failed feature rollout.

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

### Read back a natural voice veto

For an already authorised resident change, match the Bot's `Resident activation veto`
line to the exact target commit and Actions run.attempt. `preparation` means
the final observation was rejected before staging. `publication` means a
worker was staged but the last check rejected publication. Only the latter
tests the final publication boundary. Independently verify the failed job,
unchanged image and previous active revision, and normal health. Do not
retry the change to obtain evidence.

The two flags record observed events since the final empty revision, even
after a leave or resync. They do not establish the sole cause. A join is
the SDK's observed transition from no room to a room for a human in the
configured guild. Unknown members, missed events and gaps can leave flags
false. Missing diagnostics are inconclusive. Never count a routine comparison,
an in-flight frame or a Fly image replacement as a resident veto. No line
can approve a release. Retain manual checks and never induce a live incident.

### Runtime memory

The image includes a fixed numeric lookup script. It uses only POSIX shell
builtins with an empty environment. Neither the package nor a member query
becomes shell code. The Bot checks every slot before activation and matches
the sequence number and value on every lookup.

Feature Machine Exec uses a small native Linux sender from the installed
image. A separate digest-pinned build stage compiles it. Only the executable
is copied from that stage, linked to the runtime's existing libcrypto,
zlib and libc. Rebuild with the pinned builder when changing the sender.
It checks the image switch, SHA, compressed payload digest and peer UID.
A fixed shell emits the completion marker only after a successful process exit.
The owner still checks for a root caller on the Linux abstract socket. The
paired voice check uses its original independent execution path.

## Failure and rollback

- Keep A on invalid data, memory pressure, failed staging or stale predecessor.
  Require 64 MiB available before and after staging on a bounded cgroup or
  small guest, and no swap in use. The isolated 216 MiB peak check is separate.
- Exit of the active worker drops it. A bad reply or a 200 ms pipe timeout on
  a lookup or health probe discards that worker and resolves on the prior
  worker and its complete snapshot, then image defaults if needed. Keep at most the
  current and previous workers after staging. A third can overlap temporarily
  while the next version is being checked. No user action is retried.
- An uncertain control reply or failed post-check holds the job. Never infer
  rollback or deploy another image automatically. Inspect the installed image
  and the active revision before a separately approved recovery.
- This is volatile. Restart of the owner or the Machine loses hot packages and
  resets to the image settings. After automatic fallback or restart the next
  incremental push with a mismatched predecessor is refused. Reconcile the
  reviewed settings and use a separately approved full maintenance release.
  For complete withdrawal disable package selection before removing the
  receiver through ordinary maintenance. No database migration or data rewind.

## Evidence required

Run `python -m unittest discover -s tests -p 'test_resident_release.py'`
and `python scripts/verify.py all`. On a public standard GitHub runner the
PR-only trial runs with one CPU, 256 MiB, no swap, no external network and a
read-only filesystem. It exercises the real SDK menu and a separate local
delivery process. Three fresh Linux trials run the installed sender with the actual
argument vector and abstract socket in a network-isolated container. Its
test server accepts the non-root fixture sender. Separate network-isolated
fixtures exercise the installed binary with valid and invalid frames, including
an endpoint owned by the wrong UID. Workstations use a Python protocol reference
and a private filesystem socket without peer checks. Neither tests Fly Exec
or production root authorization. Compare raw cgroup current and cumulative
peak bytes at startup, before sends, during all staging checks and after
shutdown. Do not infer guest MemAvailable from a cgroup limit alone. A healthy switch must keep one Gateway connection, acknowledge every
heartbeat, handle a pre-opened form using the new version and preserve
existing routes. Both child exit and stall must restore A without missing or
duplicating a callback. Alongside SDK searches, synthetic interactions invoke
the three private entry handlers on the loaded Bot. Confirm that a Tonight
worker exit restores the previous order, a club rollback preserves the new
order, and a stalled bar worker retains both earlier changes. Count these
fixture replies separately from SDK exchanges. The fixtures stub Discord
responses and access lookups. Tests do not prove live Discord availability, remote
transport identity, effects of real caches, host availability or invoice totals.

Before a real switch check gross organization usage before credits including
storage, snapshots and transfer. Keep the US$4 alert and stop optional growth
there. Hold if the month including reserve cannot be projected strictly below
US$5. Alerts are not a hard cap. The trial provisions no Fly resources.

## Bundled private search ranking (Draft)

Both fixed orderings ship inside `features/menu_search.py` with the reviewed
image. A preserves the existing shortlist. B prefers shorter menu paths only
within a score tie, preserving order at equal depth. Both retain the existing
four-result cutoff, matches, buttons and private reply path. Only the isolated
test selects B. The application defaults to A on every start and for unknown
selections. A stale file, alias, environment value or restored database cannot
authorize B. The image excludes the ranking lab and its interpreter.

This phase needs no separate feature signer. It accepts no external program,
package selection, new IPC command or persistent rank state. The four current
release files and their schema stay unchanged. A code change still needs an
approved image rollout, which can disconnect. Do not report live handoff,
automatic restoration of B, or continuous service from this test.

Before any future rollout use the existing single release lock and reconcile
the installed image and active feature revisions against its last receipt.
Keep the current review, voice, backup, cost and health gates. Record the
image, active package, ranking evidence, predecessor and outcome separately.
A package SHA alone cannot establish which ranking ran. If evidence is
missing or inconsistent, hold the next change for manual reconciliation.
Keep the original search available. No release receipt is written by this PR.
To remove the bundled choices use ordinary approved image rollback after
checking compatibility. No ranking data migration is needed.

### Permission proposal for a future signed manifest

Review separately before enabling any independently delivered selector.
The current production job and PR workflow keep their existing permissions.
The following is a proposed job-local difference only for a dedicated signer
on protected main, isolated from the Fly job and its credentials.

```diff
 permissions:
   contents: read
+  id-token: write
+  attestations: write
```

Follow [GitHub artifact provenance](https://docs.github.com/en/actions/how-tos/secure-your-work/use-artifact-attestations/use-artifact-attestations).
Require a pinned, reviewed signing workflow, repository, protected ref,
approved actor, run and attempt, exact source revision and manifest digest.
Limit the public manifest to non-sensitive version metadata, including the
image, selector, generation and predecessor. Verify provenance separately
from operator approval. Never accept an attestation produced by PR code.

A valid old manifest can still be stale. Before enabling automatic restore,
require an independently retained latest record, updated after live readback
and on subsequent rollback with a higher generation and the retired version.
A pending, missing, contradictory or unreachable record must leave A in place
and require reconciliation. The offline CI checkpoint lasts one run only.
