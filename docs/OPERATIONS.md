# Con9sole Bartender Operations

## C9-32 unattended handoff candidate (inactive)

The installed workflow still requires the supervised procedure below.
`scripts.release_dispatch.supervise` is the protected host entry for a
single image release. It passes the required reservation, policy and image plan to
`_run_reserved` and invokes `scripts.automatic_release.handoff`.
These have no CLI, deployed caller or default transport. They run on an independently protected controller with a verified
local checkout and pinned data root. Never execute it from the target checkout
with production credentials. The job carries observation evidence only.

* First migrate the existing sole ledger under an authorized maintenance
  window. Do not run separate legacy and new locks. Before claiming, verify
  the signed mandates, GitHub history and run, existing image and volume,
  controller identity, current gates and the next epoch against a closed
  ledger and independent witness. The inner handoff requires that same
  reservation. Never adopt someone else's claim. The release issuer must separately sign the canonical `_policy` payload under
  `con9sole.release.automatic.v1` in the controller observation directory
  (`automatic-release.json` and `automatic-release.sig`). Bind the observation
  mandate, exact grant, approved history, CI attempt, route, feature switch
  and both prior receipts. No emergency, rerun, Admin receipt substitution
  or fallback. Removing either mandate stops further admission.
* The controller reads the sole ledger and independent witness and signs a
  fresh nonce for each phase under `con9sole.release.automatic.lock.v1`.
  Match the policy and reservation while held and again when sealed
  (uncertain), including the exact archive digest at sealing. Never issue a
  second reservation or accept a cached signature in the handoff.
  Use a separately provisioned, single-identity controller agent at
  `lock-attestor.sock` in the protected controller directory. The controller
  reconstructs the receipt from the signed mandates, a fresh ledger read,
  the external witness and, after sealing, the retained archive. It uses
  the pinned controller public key only. The observation socket cannot
  substitute for the controller, and no inherited agent is consulted.
  Keep the agent inaccessible to checkout code, the Bot and the job.
  If the agent disappears or changes, halt and reconcile the original
  reservation. Never provision a replacement from the workflow.
* Reserve space for one verified archive plus the next release and the
  existing free-space floor. Never prune here. The receiver independently
  checks the fresh challenge-tagged comparison. After acknowledgement,
  retain that same directory as the rollback copy under the writer lock.
  Stop on leftovers, collisions or changed identity. Reconcile interrupted
  moves manually. Recheck persisted idle state, plan digest, policy and
  continuous coverage before and after sealing. Do not extend any window.
* The protected submit adapter must atomically recheck the current grant,
  pinned image and machine, voice revision, backup and absolute deadline on
  the same host. Call `request.require_fresh()` after the final readback at
  dispatch. Both clocks must still be valid under the earliest voice,
  identity or grant deadline. No enqueue or retry. A sealed fence,
  cancellation or uncertain result requires independent reconciliation before
  reuse. A submitted request still needs actual runtime, health, continuity
  and rollback checks. For a separately authorized code rollback verify
  the previous image, machine, volume and active version pair. Preserve
  subsequent writes and delivery receipts. Never rewind data automatically.

The controller requires a separate canonical `release-images.json` and
`release-images.sig` signed by the pinned issuer for
`con9sole.release.images.v3`. Build canonical bytes with
`release_dispatch.image_document` on the independently managed issuer.
Verify the approved scope before signing. On the original controller, freeze
all operators and reconcile every claim before retiring the old gate. The
independent issuer must pin the ordered, closed history (SHA-256 of the
compact JSON array of all original rows in rowid order, ASCII escaped, no
trailing newline) as `legacy`. An authorized offline custodian must verify
that history under an exclusive transaction and retire the old identity to
`retired:<generation>` in place. Verify old clients refuse acquisition. Keep
the file in its original protected location and prohibit rollback of that
store. An idle status, copied history or restored snapshot is insufficient.
The controller rechecks retirement before claiming, dispatching, recovering
and closing. The controller and independent witness must both verify v3.
No runtime path performs retirement, creates a ledger or re-enables the old
writer. If cutover is interrupted, hold both sides for reconciliation.
 Bind the exact automatic policy
digest, both immutable image digests, explicit recovery decision, public
trust configuration, machine approver and distinct DER SHA-256 fingerprints
of the witness and supervisor certificates. Old or incomplete plans fail.
This helper cannot sign or enroll identities.
Only a trusted supervisor may supply independent image, live readiness and
terminal health evidence. Bind the single update-only operation to the
source digest, persistent volume and machine at the send. No build or retry.
Nine known results for the exact running and active revision are required.
Only confirmed failure with fresh independent recovery checks, including
voice, active work, data compatibility and budget, can use the separately
approved previous digest. Unknown results require reconciliation. Verify
the original version pair after recovery. Never restore old application data.
Only close after the terminal result is independently authorized by the
witness and read back the closed epoch before reporting success. Treat
any uncertain claim, submission, recovery or close as requiring reconciliation.
Never infer release of the lock from an exception or an expired grant.

For each controller and witness, prepare independent post-boot readbacks
with `scripts.release_health.prepare` on the verified runtime side before
requesting a verdict. Supply the sealed request, immutable signed image plan,
grant expiry and independently read process start, process instance, image,
volume, live Bot observer run ID and active SHA. A reconnect invalidates
the prepared reader even if the new heartbeat was never persisted. Require
the unique newest run to match the live observer. Authenticate the result over the protected readback
channel and bind it to that request digest. Never expose the Bot environment
or raw check output to the controller or witness. The adapter alone provides
no transport or authority. Keep slow checks outside the one-second witness
exchange. Eight successful subprocesses and a fresh ninth inspection are
required. The entire batch expires within 30 seconds or the current grant,
whichever comes first. A known post-start observer heartbeat aged at least
120 seconds is a negative only while the original plan, process and schemas
still match. Missing or pre-start samples, clock drift, errors and partial
checks cannot authorize recovery. Prepare new evidence after recovery.
The installed supervised verifier continues to stop on the first error.

Keep the witness on a separate protected host outside the ledger restore
domain. Its supervisor supplies an exclusive mutually authenticated TLS 1.3
stream, independent peer pins and a pre-enrolled high-water record. Serve
one request when readable and close on error. An independent local policy
must authorize each exact transition, send, recovery and terminal close.
Reject missing or stale grants. Do not reconstruct the record from the Bot,
the job or a restored ledger. The witness stores two single-use receipts per
epoch. It cannot transfer ownership or create a new lock. Any lost reply
requires reconciliation even if the command never arrived.

Provision a separate private `witness` directory under each protected
observation root, with its own local.crt, local.key and peer.crt. The server
name is witness.con9sole.invalid. Only the TLS library loads local keys.
The independently managed transport provides an already-connected private
stream to `release_witness.serve_channel` and a fixed private dialer to
`release_witness.connect_controller`. Neither endpoint opens a listener,
chooses an address from a job, or installs any credentials. Both sides must
verify the signed plan independently. Use a fresh session after a confirmed
update and again after confirmed recovery. Before evaluating health the
original supervisor must match its in-memory ACK to the witness's durable
sealed epoch, exact send digest and recovery bit. The witness rechecks local
authorization and current machine, image and volume without writing. This
is not reconnection on error. Never redial after an ambiguous send or lost
readback, reuse a previous session, or adopt a different process's claim.

The independent supervisor opens `scripts.release_witness_policy.enrolled_store`
before serving the authenticated stream. It must use locally enrolled public
pins, separate read-only copies of the signed observation, release and image
documents, verified closed ledger history and its own live evidence. No
controller private key is copied. Keep the approved pre-cutover context
separate from the current runtime probes. Never source the history, enrollment,
sealed request, health or recovery readiness from an incoming witness command.
The witness reconstructs each phase digest. Its record now binds the exact
policy at claim time. Reject old schemas and missing data, including after
restart. No automatic upgrade or reinitialization. A lost response must
not trigger a second send, even on a new process.

Keep supervision alive outside the machine being replaced. A local agent
on that machine may check the data and voice state, but cannot attest to
its own successful replacement. A worker on the same restored disk as
the ledger cannot be its independent witness. The isolated tests do not
enroll these endpoints or prove availability across a real update.

Activation requires separately verified issuer isolation, authoritative live
readbacks, migration of the single lock with its independent witness, a
bounded submit adapter, capacity and supervised acceptance. Do not enable
without all of them. Until activation revert this isolated change to withdraw
it. The current workflow and all recovery procedures remain unchanged.

## C9-32 installed supervised path (#452)

The production workflow in this candidate is unchanged from main at
`5bf2989`. Merging to main still starts the existing production procedure.
Do **not** merge to test it. The incumbent Bot handles the final private
observation. A new receiver cannot approve or change its own installation.
Use the existing single lock, explicit authorization for the entire pending
range, exact-head review and CI, fresh checks, backup, recovery and post-release
verification. An expired or unacknowledged report stops the release.

The proposed split between ordinary CI and signed promotion is an **offline
fixture** at `tests/fixtures/unenrolled-release.yml.txt`. It cannot run from
Actions. It would return `ci-only` on a stock runner, so it must not replace
the working release workflow before independent enrollment, end-to-end
acceptance and a separate activation decision. There is no runtime fallback
from a failed admission to a manual or emergency release. The receiver can
only compare evidence and is disabled without enrollment. This version does
not guarantee unattended subsequent releases.

### Release authority boundary

The admission client reads only the externally managed public enrollment
`/etc/con9sole-release/authority.json` on Linux or the canonical
`/private/etc/con9sole-release/authority.json` on macOS. Never follow a
link to a different enrollment or substitute a repository file. It pins Machine, lock generation and
separate Ed25519 keys for the range issuer and live lock controller. Do not
bootstrap it from checkout, a job input, an environment assertion or an
observation key. A missing installation stays CI-only. Incomplete installations
fail. A stock hosted runner has no such enrollment. Root ownership alone is
insufficient if a job can modify it. Independent provisioning and isolation
from candidate code must be verified before enabling this route.

The only permitted transport is a dedicated Machine Exec channel restricted
to the exact command `/usr/local/libexec/con9sole-release-readback`. Never
give it the deployment key or the observation identity. No command, secret,
external signer, privileged client installation or migration is installed by
this PR. The protected command must authenticate the exact caller and phase
independently before using `release_control.respond`. Do not expose that
handler directly to workflow input. The controller supplies the already-held
fence and a fresh authoritative policy read on every call. The attestor signs
only lock responses. The separate issuer binds the release evidence, full
first-parent range, CI attempt, route and grant. The current supervised checks
remain mandatory. Never substitute an observation approval for a release grant.

Reconcile the old authority and quiesce all writers before moving the single
ledger. A live independent monotonic witness outside its restore domain is
required. Never create a competing lock. The release CLI cannot acquire or
release one. The last reservation requires a durable uncertain-state readback
against both the ledger and witness. Lost replies require terminal reconciliation,
never another seal. Do not restore an earlier lock database on Bot rollback.

### One supervised installation is a condition, not a proven outcome

Keep the installed v2 probe and its human confirmation intact. This image can
also start a **comparison-only** receiver in the Bot process. No enrollment,
no listener. In a separately provisioned private Bot directory the exact
`shadow-only` record binds protocol, installed image, Machine and certificate
pair. Only the local `shadow.sock` accepts a mutually authenticated session.
An occupied path is never replaced. A crash leaving that path, missing trust
or a different workload requires reconciliation. Do not fall back to TCP.

The isolated direct host uses `connect_shadow` and an independently gated
archive adapter. Only after the first live sample can the adapter correlate
an online backup to this session and its fresh challenge. The Bot checks the
returned backup under the fixed data directory, including the plan digest
and every file checksum. It never writes or prunes a backup. Tagged backups
cannot request pruning. A single private `.comparison-v1` directory under
`release_backups` is excluded from normal retention. Creation requires room
for both copies and the usual free-space target. Count pending SQLite WAL
bytes and recheck space before publishing a ready marker. Even an empty or incomplete
directory blocks another comparison. Keep it until independent reconciliation.
Only the authorised custodian may then remove that exact temporary directory
after verifying its identity and contents. No automatic cleanup or retry.
The production backup command is unchanged and cannot
serve as this adapter. An untagged archive or old success cannot satisfy it.

No host adapter, issuer, lock migration, enrollment, new production permission
or automatic activation is installed by this change. Before arranging even
the supervised step, verify the independent authority and sole lock, the full
pending range and both sides of a supported handoff. Rehearse the subsequent
authorized release without a human, including failed handoff and rollback.
After installation require a live comparison and a separately reviewed
controller before any change to the installed cutover condition. A diagnostic
success never satisfies that condition. Discard the draft for rollback.

## Production

- GitHub repository: `jeff-drlecter/Con9sole-Bartender`
- Default branch: `main`
- Fly.io application: `con9sole-bartender`
- Fly.io region: `sin`
- Persistent volume mount: `/data`

Never place Discord, Twitch, GitHub, or Fly.io tokens in repository files or logs.

## Normal release flow

1. Create a branch and draft pull request.
2. Confirm Python compilation and unit tests pass.
3. Merge only after all GitHub checks succeed.
4. The `Fly Deploy` workflow deploys `main` automatically.
5. Confirm the workflow's `Verify Fly.io machine status` step succeeds. It verifies the runtime commit and runs the nine checks in `scripts/verify_release.py` over one SSH connection. Each check runs in a separate Python process. The log names and times each check. A failure stops the remaining checks. If the connection drops, verify the live image and investigate the last started check before considering a retry.
6. Run `/ping` and one read-only command such as `/menu` in Discord.

## Resident feature packages (Beta, disabled by default)

Only public search aliases, private Tonight ordering or row layout, the club shortcut and
the private bar layout qualify, one per release. See [scope, installation order,
rollback and acceptance](RESIDENT_RELEASE.md). The image SHA and the in-memory feature
revision can differ. Retain all manual, backup and idle checks. Never retry an
ambiguous feature cutover as an image deployment.

## Optional private Live Board game check

Disabled by default. Only the exact environment value `GAME_DISCOVERY_ENABLED=1`
adds the private button and requests the privileged Discord Presence Intent.
Before an approved rollout, explain the new access to members and confirm that
the application may use the intent in the Developer Portal. Requesting an
unauthorized intent can prevent the whole bot from connecting.

The intent applies across the gateway connection. Discord can send other members’
presence updates and discord.py can hold them in memory even without a click.
This feature has no presence listener, history, analytics or background matching.
Only an explicit click requests that member's current presence (cache disabled
on this query). Compare only recognized playing titles to the account's current
game roles. Treat this as a hint, never proof of a game, eligibility or intent.
The member chooses sections in Discord's own Channels & Roles. No role write,
message to others, signup, subscription or XP event is part of this check.

Check a verified test account with a shared game, hidden activity and a selected
role. Confirm Welcome stays intact, the board stays open, and no game-specific
result appears for unavailable activity. Compare machine memory and gateway
health before and after enabling. To roll back, unset the flag and restart by
the normal approved release path before disabling the portal intent. No data
migration is required.

## Live voice comparison (Beta)

Run the existing read-only round inspection on main. For a premerge sample,
pass the full approved head with `-f candidate=<40 hex digits>`. Leave it blank
to sample current main. The workflow validates the running machine and image,
then asks the existing Bot once over a private local socket. There is no extra
worker, polling, storage, permission, network listener or schema change.
Only coverage and human count are reported. A successful inspection can show
busy rooms. It is never permission to merge or deploy.

For one diagnostic observation, select `compare_timing` with a blank candidate
on this same protected inspection. Default is off. It makes one v1 request
instead of the normal comparison and reports only fixed timing labels and
completion, even when occupied. Never use this output to assess occupancy.
Local timestamps are cumulative milliseconds from before starting flyctl.
Ready includes transport, interpreter startup and buffering. Remote import,
version/request preparation and exchange durations use the remote clock.
The result marker follows a valid count. End, stdout EOF and observing process
exit are distinct. A timeout can leave a partial sequence. The diagnostic
uses the comparison's 15-second limit and cannot prove the paired 5-second
check or reproduce the final persisted check. Leave it off to restore the
normal output. No Bot, database or deployment workflow changes are needed.

The pinned SDK drops [Server Home (type 20)](https://github.com/Rapptz/discord.py/pull/10553)
from its cache. Compare the raw Gateway guild sync and scoped HTTP channel list.
Accept at most one matching home without voice fields or obfuscation. A conflicting
ID, an unrecognised type, or a change to the home requires a fresh complete sync.
Recheck this assumption before upgrading discord.py.

With the production comparison probe installed, discord.py 2.7.1 first
resumes normally and replays queued events. After RESUMED the Bot requests
a fresh session on the same client at the next receive boundary. The SDK
handles the non-resumable reconnect and its normal IDENTIFY delay (5 seconds
plus connection and sync time). Interactions and events during that brief
offline window can be missed. When eligible, retire pending READY work on
disconnect and recheck at the replay boundary to cover slow and fast resumes.
During a slow socket close, suppress the stale SDK ready callback and event.
No member is moved and no inspection triggers a reconnect.

At most one recovery attempt is made until the next validated full guild
snapshot, with a limit of four per rolling 15 minutes per connection loop.
If throttled, the SDK changes, or full sync fails, coverage stays unknown.
Wait for a fresh sync. A restart is never evidence of idle rooms.
Revalidate the per-socket poll boundary, parser ordering
and reconnect signal before any SDK upgrade. Rollback to the prior image
restores the passive reader with no persistent data changes.

1. Install the reader under the existing manual checks. An older runtime
   cannot answer. Keep private Admin `/levels voice_check` before merge and
   immediately before cutover, alongside all persistent and backup checks.
2. Compare aggregate results privately during idle, occupied, enter/leave
   and reconnect events. Count stages, AFK and non-EXP users. Stop on busy,
   stale or unknown data, disagreement or incomplete coverage. RESUMED alone
   cannot clear lost coverage. Wait for a fresh READY and complete guild sync.
   Never force a disconnect or move members for testing.
3. Retain manual checks until real comparisons pass and an independently
   verified gate can revoke stale evidence across the final switch. The HTTP
   inventory can share Gateway blind spots. A nonce response does not prove
   the event queue is empty. Do not reuse a sample for another step or run.
   No automatic clearance is enabled. To roll back, restore the previous
   approved image and matching inspection workflow under normal safeguards.

### Private final observation (Beta) — mandatory for ordinary cutovers

Install only in two separately authorised releases. The receiver alone
does **not** gate an older runner. Keep the existing release lock, private
Admin checks, backup, automatic pair and all occupancy rules. Do not
start the first install without a supervised window for the last manual
check. Verify the running receiver and health before enabling the waiting
runner on the new base. Do not combine both changes on an old image or
use emergency mode for bootstrap. Hold unrelated releases in between.

The receiver accepts one local manual wait tied to the live pair. Only
while waiting, a fresh page-one private Admin `/levels voice_check` in
the existing admin channel can offer an acknowledgement. Match the
candidate prefix and exact run.attempt against the locked release.
Only the same administrator may click. This confirms an observation,
not ownership of the external release lock or permission to deploy.
Do not click for another operator. The new receiver waits at most 90 seconds within the
original 300-second pair. Only the human wait uses non-interactive flyctl SSH
on the exact machine with a 95-second outer limit. Require clean exit, no
stderr, a strict JSON envelope and the matching guard receipt. Never fall
back or retry. Both automated reads still use five-second Machine Exec.
Offer up to 75 seconds for human review. Withhold or
retire a page with less than 60 seconds remaining on delivery. The current
receiver governs first installation, so its old 10-second button cannot be
extended by a newer runner. A click requests a fresh inventory within four
seconds. Recheck identity, revision and the attempt before accepting. Start
the final sample within ten seconds of that new inventory's start, leaving
the full five seconds for dispatch within the original 15-second freshness
limit. The earlier displayed count alone can never authorize cutover. Missing, busy, unclear,
changed or late evidence means stop, never infer consent or retry.
Routine queries remain private and do not acknowledge a release.

**Operator checklist for the waiting runner**

1. Keep the pre-merge and pre-release checks, including fresh checks on an
   authorised retry. Have the authorised Admin ready in the private channel.
2. After backup and fingerprint comparison watch for `Waiting for private
   Admin voice confirmation` in the cutover step. Wait for the receiver to
   arm, then run a new page-one private check. An earlier report, a routine
   check without a button, or a check received after the attempt cannot pass.
   Confirm only a matching empty report with healthy Gateway, timer and Ready.
3. One bounded local request on the existing machine waits for confirmation.
   No polling, new resource or external endpoint. The wait does not count as
   an automatic voice sample. On confirmation the original persisted-state
   comparison and final independent five-second probe still run, then at
   most one image update or feature apply. Missing evidence stops both.
4. On failure, check the terminal run and both live revisions. Do not retry,
   fall back to an image or accept late evidence. Older runners cannot
   satisfy the enforced receiver. Keep compatible runner and receiver
   during rollback. Stop for a separately reviewed recovery if either is
   unavailable. Do not roll back just the runner or use emergency as fallback.

The separate protected emergency path is unchanged. This does not eliminate
the existing race after the final sample or implement lock-holder identity
inside Discord. No claims of a successful switch follow from a button click.

### Ordinary deploy voice veto (Beta)

Keep both private manual checks above. A successful comparison can report
people present. Only an explicit zero with the exact paired reply passes
this additional check. It confers no authority to merge or deploy.

**Install in two separately reviewed and approved releases.** First ship
the compatible Bot probe and receiver checks under the existing workflow.
Confirm its running SHA and health before reviewing the workflow change
against that new main. Do not merge both stages into an old runtime.
An old probe cannot answer the paired request and blocks ordinary deploys
before backup. Never use the emergency path to install or bypass this gate.

On the same runner, after persisted preflight and again after backup,
fingerprint comparison and the final persisted check, ask the single
running machine for a fresh observation. The second call wraps the exact
image update. It consumes the first observation once, including on failure.
Each response must arrive in under five seconds including transport.
Each paired read uses a fresh Fly Machine Exec command on the selected
machine. The final command runs the candidate idle check with the matched
fingerprint, then the paired probe on that same machine. The five seconds
include connection, both checks, child and CLI exit, and validation. The
deadline is checked again just before invoking the image update. Only the log observer waits for
a local marker. That marker cannot authorize an update. A failure before the
marker ends observation without fetching logs. A final deadline failure
after the marker still prevents deployment, even if log reading has begun.

The runner logs total milliseconds and, for valid empty replies, persisted
and probe durations measured remotely. The remainder includes transport,
startup and teardown. The CLI can exit successfully even if the remote
command failed, and JSON may omit a zero exit code. The remote wrapper
verifies the exact arguments and decompressed candidate source by digest,
runs the guard from /app and attests only after a clean child exit. Require
that marker, clean CLI exit, strict JSON and an exact v2 zero reply.
Machine Exec buffers output. A timeout cannot identify which stage stalled.
The optional read-only comparison still measures the SSH path separately.
A changed fingerprint, blocked or unreadable
store, occupied room, unavailable probe, broken echo, stale evidence and
local launch failures all stop deployment. The installed probe cannot
distinguish a revision change from incomplete coverage in its reply.
Never print transport output or repeat a failed attempt automatically.
Do not fall back on failure. Reverting the transport change under the normal
release process restores the prior SSH transport with the same v2 Bot.
The pair expires after five minutes across backup. Both clocks are monotonic and
only compared locally. The running probe remembers GitHub run and attempt
numbers in memory for its lifetime, refusing new pairs at 4,096 entries
instead of evicting old ones. A process restart drops the pending pair and
the history. There is no durable cross-restart deployment ledger. Never
retry an uncertain update. No extra worker or periodic checks are required.

The Bot checks the same Gateway revision at both reads and requires an
idle local WebSocket receiver with no queued frames or partial compressed
message. Recheck the private projections before changing discord.py 2.7.1
or aiohttp 3.14.5. A disconnect, resync, visibility change, join followed
by leave, unsupported receiver or missing coverage stops the attempt.
Neither SSH output nor member details are published. The separate protected
emergency process below and its manual checks remain unchanged.

Only a parsed update for an already cached human outside voice and stage
can leave the member revision unchanged. The pinned parser must demonstrate
unchanged roles, screening, join time, timeout and flags on that guild. Missing parser
evidence, updates to the Bot, membership changes, and all voice transitions
still invalidate the observation. During HTTP inventory a fixed local
`scope_revision` diagnostic distinguishes a changed revision from socket,
sequence, readiness, guild, identity, intent, pending parser or rate limit
failures. An older `scope_changed` alone cannot identify the cause.
No category permits a retry or clearance. The running image supplies this
reader, so the initial install still has to pass the previous reader.

This cannot see events in transit or cancel an update after dispatch.
There is still a race from the last observed sample through CLI startup
and until the new image takes effect. Hold on any disagreement. After
an uncertain call verify the running SHA and health before any new attempt.
To revert, restore the prior workflow and runner scripts together under
the normal gates before reverting the compatible probe. No data migration.

## Routine checks

```bash
gh pr checks <PR_NUMBER> --repo jeff-drlecter/Con9sole-Bartender
gh run list --repo jeff-drlecter/Con9sole-Bartender --limit 10
flyctl status --app con9sole-bartender
flyctl releases --app con9sole-bartender
flyctl logs --app con9sole-bartender --no-tail
```

A healthy deployment has a completed GitHub workflow, a completed Fly release, and a `started` machine in `sin`. Machine state alone does not prove the Discord connection is healthy, so confirm `/ping` after functional changes.

The **Discord deployment gap** in the Fly Deploy job summary measures from Fly signalling the old process to shut down until the replacement's first Discord ready event with the persistent welcome verification button registered. It uses Fly log timestamps for the target Machine during this rollout and checks the ready event's image commit. This is a readiness estimate; a real button click is a separate check. Build time is excluded. Missing, ambiguous or out-of-order markers and failed deployments are reported as unavailable. The observer only reads the short Fly log buffer; it does not contact members or store log contents.

### Slash command registration during startup

The first boot syncs the empty global registry and the configured guild's commands. Each successful sync saves a hash of its definitions in `/data/command-sync-v1-<application>-<scope>.json`. A later boot skips the Discord request for each unchanged scope. Changed definitions and failed requests get another sync. Look for `skipped sync scope=` in the startup log and compare the deploy gap on the next routine rollout with unchanged commands.

Admin `/reload` always syncs the guild. If Discord's command list was changed externally, the volume was restored, or a release predating these receipts ran in between, set `FORCE_COMMAND_SYNC=1` for one startup to reconcile both scopes, then clear it. A receipt that cannot be removed blocks the overwrite for that scope; restore write access before retrying. The bot can still connect to the gateway.

After syncing the Welcome verification message command, grant the configured Helper role access to that single command in Discord Integrations. [Setup and acceptance](WELCOME_VERIFICATION.md)

### Restart with recoverable recruitment cards

The normal readiness report still counts every active plan. A bare `--require-idle`
still holds all of them. The reviewed deployment runs `--require-idle --record-plans`
before the checked backup and `--require-idle --match-plans DIGEST` before replacement.
The latter requires a byte-identical plan book at preflight, backup readback and cutover.
Any difference, missing proof, active voice session or pending delivery holds deployment.
Never create markers by hand. Check live Discord voice occupancy separately.

The original fast path covers only published, unchanged instant cards for a single host with no participants, prior
joins, edits, events, reminders, voice work or other activity. Hold during
the first and last five minutes. Unknown plan variants never qualify.
The bot restores persistent controls on the same messages. Do not cancel, archive,
or replay a card for a restart. After startup check the original card and plan
record. These checks are point-in-time observations, not a global lock.
If reverting, restore the workflow and its scripts together.

#### Full plan checks (Beta, ordinary releases only)

The read-only workflow uses `--report-plans`. An active plan still counts as active.
Only consider an exception if the report explicitly shows `resumable_scheduled=true`
or the existing untouched-instant flag, all other guards are clear, and both manual
voice checks are performed at their usual times. A missing flag, an old workflow or
a successful inspection alone grants no exception. Keep bare `--require-idle` strict.
Do not use this exception during an emergency release.

Install this change only in a window allowed by the previous main. Never use a
candidate inspection to authorize its own installation. The report, preflight
and final read require the running image's matching `scripts/scheduled_restart.version`
for this exception. Old images can still restart when idle or under the original
instant-card policy. Ship and roll back the policy file with the inspector.
Never supply the file through a volume or create it on a running machine.

The `resumable_scheduled` field reports the full plan checks, including completed
assembly delivery and instant recruitment with signups. All active cards must
qualify together. Use the installed schema-2 reader and the following limits
both before backup and immediately before the switch.

- Open bookings need more than 30 minutes until assembly. An untouched new
  card may not have a refresh result yet.
- Already due bookings need a confirmed assembly message, a healthy original
  card, over five minutes since the start and over 30 minutes left. Restore
  both controls and the waiting list. On startup the existing routine may
  silently refresh the same assembly message after checking its author and
  source. Never replay an uncertain send or create a replacement.
- Revised instant recruitment with confirmed signups needs a healthy card,
  at least five minutes since posting and over 30 minutes until expiry.

Hold for outstanding notifications, events, room work, uncertain or conflicting
IDs, new occurrences, unconfirmed signups or unknown fields. Reserve the whole
30-minute job window for expiry checks. The RSVP, late status, waiting list and
both reminder choices must survive. Hold if `plan_memory_only_possible` is true,
including on the original instant path. An FC Clubs picker always takes the
full plan path and requires the installed v3 reader, even for a solo host.
Do not use the v3 rule to install v3. The old image cannot attest to, export
or restore memory-only choices. Wait for those cards to close normally.

**Private choices.** The new private panel discloses the voluntary two-hour
retention before selection. Only an explicit choice creates a receipt. Reading
does not renew it. Reopen the roster from the original card after restart.
The old private controls expire. The new ones check participant, current
permissions, source and card again. Withdrawal, departure, occurrence change
and game launch invalidate the choice. Expired data is unusable even before
the next cleanup tick. There is no retroactive import or notification.

The only extra field in the schema-2 book is an opaque digest, `fc_choices_v1`.
Its nonce and private rows live on the same volume in a mode-0600 temporary
file excluded from release archives by the existing temporary-file rule.
A single writer stages and syncs a new snapshot before atomically replacing
the book, then retires the previous file. After a crash only the file bound
to the committed book counts. Do not delete temporary choices during rollout.
Disk snapshots are outside the application archive policy. A release backup
alone cannot restore selections after volume loss. A missing, unsafe or
inconsistent referenced file disables the picker and holds releases pending
reconciliation. Preserve the live volume. Do not infer choices or clear a
reference to force a release. Hold if any choice expires within the job
window. Use a v3-compatible rollback image while choices are possible. Before
returning to an older reader, wait for a normal idle window with no eligible
FC picker and no active reference. An old reader can load the roster but
cannot manage choices.

For this path, match the entire plan file again on the running machine after the
nine health checks using the digest verified against the backup. The extra read
uses the existing SSH session and logs no roster. Recheck the original card and
controls before closing the release. A late signup, a change of consent or even an
unrelated plan edit after the final preflight can cause a mismatch. Stop further
releases and reconcile the current records with the verified backup. Never restore
a stale file over newer signups, resend a reminder or retry deployment automatically.
The file checks do not freeze writes or guarantee uninterrupted interactions.
Rollback the workflow and the inspector, preflight and runtime verifier together.
No storage migration is involved.

### Emergency voice release (Beta, manual only)

Normal main pushes and ordinary manual runs skip both emergency jobs. Keep
`production` and its existing protection unchanged. Adding a required reviewer to
that shared environment would pause ordinary releases too.

For a separately authorised setup, an administrator must first provision
`emergency-voice` with protected branches only and Jeff (GitHub account
`jeff-drlecter`) as its only required reviewer. No Fly token or other secret
belongs there. Disable administrator bypass. If self-review is disabled, another
authorised operator must start the run. The policy job checks the existing
[environment](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments)
before the review job references it. Missing or unreadable policy stops the request.
The review job checks the approval before production starts. Production rechecks
the same environment ID, approval and version before using Fly, during preflight
and immediately before cutover. Never configure the gate by running the workflow.
Do not rely on this path until independently verified in GitHub.

The first installation must use an ordinary idle release. Both emergency reads
require the running image to provide the in-memory plan validator. The checks
never open a writable plan store or trigger its migration. Missing CI links to
the PR or a different tested base also hold the run.

1. Obtain Jeff's incident-specific permission for a single PR and exact reviewed head.
   Record 06 acceptance, successful required jobs, live voice check, absence of other
   blockers, budget and recovery evidence. A persisted session cannot establish live
   occupancy. Stop on unknown evidence. Never move users or clear voice or EXP data.
2. Use the normal protected merge. Let its automatic job finish. Only consider a
   manual attempt after confirming the sole hold was persisted active voice before
   cutover. Never repeat a successful or uncertain cutover. Require the running
   commit to be the merge's first parent and the merged tree to match the reviewed
   candidate. A changed base that changes the tree requires review again.
3. On the existing Fly Deploy workflow select protected `main`, check
   `emergency_voice` and enter the PR number, full reviewed head, full resulting
   main SHA and a public non-sensitive reason (5–160 letters, digits, spaces or
   simple punctuation). Jeff must approve that run's `emergency-voice` review with
   the exact comment `VOICE <run-id> <number> <head> <main> <reason>` using single spaces.
   No prior comment, rerun, checkbox or chat approval substitutes for the
   [run review history](https://docs.github.com/en/rest/actions/workflow-runs#get-the-review-history-for-a-workflow-run).
   Public read-only GitHub API failures, rate limits and ambiguous responses hold the run.
4. Check the UTC audit lines before backup and before cutover. Both live reads
   must validate the old runtime and the persisted session records. Only verified
   active voice changes to a warning. No active plan qualifies, even an untouched
   instant card. Active or unsettled invite links, pending voice cleanup and room
   updates also block. Delivery, runtime, migration, backup restore, plan fingerprints,
   single machine, post-deploy SHA and health gates still apply.
5. Record run ID, reason, versions, requested cutover and the observed shutdown
   and ready timestamps from the job summary in the incident record. Follow normal
   Discord acceptance and rollback checks. If the pair is unavailable, record
   unknown downtime. A window alone proves no missing EXP. Reconcile only verified
   missed intervals against the existing ledger with duplicate protection and an
   audit trail. Never infer points, replay notices or auto-award. Restore the
   workflow and matching scripts together if reverting this policy.

### Retiring the legacy weekly activity reminder

The admin-only `/activity_add`, `/activity_add_time`, `/activity_set`,
`/activity_remove_time`, `/activity_delete` and `/activity_list` commands and their
minute timer are removed through normal startup command sync. The separate
`/約局` signup, room, plan, reminder and recovery lifecycle is unchanged.

The existing Fly predeploy idle checks execute the candidate readiness script on
the running image before backup and again immediately before replacement. While
`/app/cogs/activity_reminder.py` exists, require
`legacy_activity_state=checked_read_only`, `legacy_activity_records=0` and
`legacy_activity_slots=0`, alongside all existing gates. The script reads only
`ACTIVITY_REMINDER_PATH` (default `/data/activity_reminders.json`) and prints
aggregate counts, never names, IDs or schedules. Inline `python -c` uses Docker
WORKDIR `/app`; it does not rely on `__file__`.

If either count is nonzero or the file/image cannot be verified, stop deployment
and ask the owner how to preserve or migrate the activity. Do not clear records
or bypass the gate. A past zero count is not fresh evidence. The check is
point-in-time, not a lock: avoid legacy admin changes during cutover.

Keep old JSON and migration backups on the volume and in normal release backups;
no migration or deletion occurs. After retirement, readiness reports
`legacy_activity_state=retired` without opening the archive, so future releases
need no empty file. A rollback to old code re-enables the timer against preserved
data and needs review. After an authorized release, verify the six commands are
absent and `/約局` still opens; offline tests cannot prove Discord's live command
registry or delivery.

## Release diagnostics

Use Python 3.11 and `python scripts/verify.py all --jobs 2` to reproduce the CI gate. The first Fly preflight sends the three checked-out scripts in a single SSH command, in order, using separate Python processes. A failure stops before backup. The second idle check after backup still uses a fresh connection immediately before cutover. If the workflow fails, check its summary and the failed step. A previous image is only a rollback candidate. Verify the actual running commit and current activity before any action. Never automatically repeat a deployment or replay an uncertain notification.

In the private Bot health panel an Admin can refresh to sample Linux VM headroom. CPU is the idle and I/O wait fraction since the last sample. The first value is unknown. RAM and data disk show available percentages and the latest free and total MiB. At or below 10% the panel warns. Samples are on demand, shared across Admin views, and limited to four in memory until restart. No background polling, automatic cleanup or external alerts are added.

Admins can open 新聞來源 or 直播來源 in the private health panel. The overview highlights up to two items per source group, with uncertain deliveries first, then consecutive failures. The detail view fetches the current local observations on every page (eight per page), so entries can change position during recovery. Refresh or go back to the overview to recheck. A missing delivery timestamp does not establish a missed delivery. Partial reads do not show a total. These controls are read-only and recheck Admin access before reading and before display. Reopen /bot_health after 15 minutes of inactivity or a restart.

### Read-only backup capacity estimate

Run `python -m scripts.backup_headroom /path/to/release_backups` on an authorized, quiescent backup inventory after a completed backup. Use a synthetic directory for development. This command never prunes, takes no write lock and is not a release gate. It estimates one pass if free space is below 10%, aiming at 15% using the next release allowance (eight on first use, then three). The estimate assumes a new target and no pre-backup removals. It protects the latest four markers (new plus three prior) and checks their contents before counting candidates. Incomplete folders do not count. An integrity error stops the estimate. The reported block count is an estimate, not guaranteed reclaimable space. A changing inventory invalidates the result.

Do not use the estimate as authorization to remove any backup.

## Rollback decision

Rollback when a new release repeatedly crashes, cannot log in to Discord, loses a core command, or produces data-write errors. Do not roll back merely for a cosmetic issue that can be fixed forward safely.

Before rollback:

1. Record the failing GitHub commit, Fly release, and image.
2. Capture recent logs without copying secrets or message content.
3. Confirm whether the release changed a persisted schema.
4. Do not roll back a schema change until backward compatibility is confirmed.

To restore a known-good image:

```bash
flyctl deploy --image <LAST_KNOWN_GOOD_IMAGE> --app con9sole-bartender
flyctl status --app con9sole-bartender
flyctl logs --app con9sole-bartender --no-tail
```

Then run `/ping`, `/menu`, and the feature affected by the incident.

### Private Helper inbox and rollback

The live `private_helper_inbox.sqlite3` on the existing volume holds only open
cases. The deadline is seven days from submission, including downtime. Loading
the cog clears overdue rows before enabling reads and schedules the original
deadlines even when the dashboard is disabled. Closing a case deletes its live
row. Discord may still display a previously opened private response.

For both image and resident releases the standalone backup script checks the live
schema and integrity, creates an empty database from the fixed schema, and
verifies the restored copy has no rows. Its manifest marks this file
`schema_only`. All other stores keep their regular backup and recovery checks.
Never substitute the empty backup for a functioning live inbox during an update.
Never export the live case file or include it in a diagnostic bundle.

Before first intake confirm the platform snapshot policy and the recovery path.
Volume snapshots are separate from release backups and can retain older content.
When recovering a whole volume, exclude this inbox and its sidecars before
starting the bot. Restoring an old inbox can reopen closed cases. A disaster
restore may lose pending cases. Do not replay notices.

A rollback with open cases must retain the inbox reader, expiry worker and
schema-only backup script. Roll back unrelated changes independently. Do not run
a pre-inbox backup script against a volume containing this store. If the previous
image lacks these protections, stop and prepare a compatible rollback or a
forward fix under the usual release checks. Do not restore an older receipt store.

## Persistent data

- `/data/drink_state.json`: cooldown and recent-drink state.
- `/data/activity_reminders.json`: retired weekly activity schedules and sent cache; retained as archival data, not read or rewritten by the Bot.
- `/data/community_stats.sqlite3`: drink events, menu usage, and daily bar data.
- `/data/game_announcements.json`: newly created games awaiting a manual Update Publisher post.
- `*.corrupt.<timestamp>`: preserved malformed JSON awaiting manual inspection.

The deployment command uses `--prune-if-needed --maintain-reserve` after
the idle check. The reviewed candidate requires enough space before writing.
It rotates only after successful in-memory restore and readback. The protected
image route rotates its retained copy separately after verified health. Both
paths share the original per-target allowance under the writer lock. Running
without flags never rotates. Never use the older standalone pressure-only
mode to maintain an enrolled volume.

Keep the latest five complete copies and the last complete copy in each
Monday-based Hong Kong week intersecting the trailing calendar month,
including partial weeks. Count overlaps once. Protect up to three reviewed
major recovery targets pinned in the writer. A missing pin prevents deletion.
Duplicate pins, clock reversals, partial copies or inventory changes stop the
operation. Verify the entire inventory before removing the oldest eligible
copies. Refresh pins only through review. No periodic job or extra storage.

With both options, each release shares one removal allowance across the minimum-space check and the reserve pass. First use allows up to eight verified backups total. Subsequent releases allow up to three. Under the backup lock, a claim in `release_backups/.retention-v1/<target SHA>` consumes that release's allowance before pruning. An interrupted or repeated target gets no further deletions. Keep this directory across rollbacks. If the mandatory check cannot succeed within the allowance, the deployment stops.

The legacy pressure-only estimator does not model weekly selection. Review
`space_pruned`, `reserve_pruned`, `pruned_backups` (total), `restore_check`,
`free_bytes` and `total_bytes`. Never rerun a workflow to free space.

Never delete or replace a `/data` file without first making a backup. SQLite is the correct store for event history and statistics at the current single-machine scale; a network database is unnecessary unless multiple writers or substantially higher traffic are introduced.

## Update Publisher

Set `ANNOUNCEMENT_CHANNEL_ID` in `config.py` to the target text or announcement channel before release. A zero or invalid value leaves publishing disabled. New games are only added to the pending list; they are never posted automatically.

Update Publisher posts the update and any optional thread reply as ordinary messages in this server. Both use Discord's silent delivery with mentions disabled. Members can read them in the channel without a push or desktop notification. The bot does not crosspost to servers following the channel.

After deployment, open `/menu` → Admin Tool → Update Publisher as an Admin or Helper. Create a feature or game draft, confirm the private preview, then test Publish and Cancel with a non-production draft if appropriate.

## Dependency updates

Dependabot opens weekly pull requests for Python and GitHub Actions dependencies. These pull requests must pass the normal checks and must not be auto-merged. Review release notes for Discord, Twitch, database, and deployment behavior changes before merging.

### Twitch chat relay

[TwitchIO 3](https://twitchio.dev/en/latest/getting-started/migrating.html) removed the old IRC bot. The relay uses TwitchIO to validate the existing user token and one encrypted [Twitch IRC](https://dev.twitch.tv/docs/chat/irc/) connection for the configured chats. Stream alerts and subscriptions are separate.

- Keep `TWITCH_BOT_OAUTH` and `TWITCH_RELAY_CONFIG` unchanged. The validated login and existing `chat:read` and `chat:edit` scopes are required. An authentication rejection stops the relay. Do not paste tokens, configuration or chat text into diagnostics.
- Each Twitch login must map to one Discord channel ID and vice versa. Invalid or conflicting routes are skipped. Confirm the bot joined the intended chat before assessing delivery. An outbound write alone cannot confirm Twitch displayed the message.
- Queues are bounded. Messages can be dropped during disconnects or overload. Never replay an uncertain or partial delivery manually. Do not post test messages to public chats.
- Offline check with the locked dependencies installed and no production settings loaded:

  ```sh
  PYTHONPATH=tests python -m unittest test_twitch_compatibility test_twitch_irc test_twitch_lifecycle test_review_regressions
  ```

  This covers synthetic traffic only. For rollback, restore the previous image with its matching dependency lock and relay code together. No database conversion is required.
