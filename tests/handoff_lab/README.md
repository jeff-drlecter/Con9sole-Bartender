# Single-machine worker handoff lab

Run python3 -IB tests/handoff_lab/run.py local for the socket-pair control.
The PR-only workflow checks out the candidate SHA. Its standard Ubuntu VM runs
the same lab over **one loopback TCP connection** in a network-isolated Python
container. Only allowlisted scripts and public source files are mounted read-only.
The workload extracts the menu lookup functions, labels and locale mappings.
No Discord login, Bot startup, production volume or credentials.

A stays in the connection owner. Every trial starts a fresh B with a bounded
cache and requires the full set of 24 public fixtures to match before routing.
Single-flight reads continue on A for the first cycle. Admission may wait up
to 550 ms at the boundary. After admission a 200 ms request deadline, wrong
response or worker exit disables B and recomputes that read on A. The harness
checks every response ID, result, expected route and failure reason, including
the first request after each fault. The final healthy trial proves recovery.
Stopping the owner must give EOF. Retrying writes this way would be unsafe.

The serial Linux run checks cgroup v2 (one CPU quota, 256 MiB, zero swap), adds
synthetic resident padding toward 180 MiB, and requires >=175 MiB before the
load. It rejects memory pressure events, peak above 216 MiB and any request
taking one second or more. Six cycles per trial, no concurrent clients.
All processes, including the local client, share the limit. This is neither
a Fly performance estimate nor proof of uninterrupted machine replacement,
real Discord uptime, database migration or exactly-once side effects.
No production code depends on this lab. Close the draft to retire it.

## Concurrent Gateway trial

Run python3 -IB tests/handoff_lab/burst.py local with the pinned dependencies.
The workflow uses a second, sequential container under the same limits. The
test sends synthetic dispatches to discord.py over one loopback WebSocket.
The real SDK handles HELLO, heartbeats and ACKs. The fake peer advertises
50 ms, checks a gap and ACK processing budget of 250 ms, then deliberately
goes silent and requires SDK close 4000. The SDK timeout here is 800 ms.
These are accelerated lab thresholds, not production settings. Both ends
share a loop. Monotonic arrival gaps include stalls on that loop.

Each of eight trials has a distinct cohort of twelve synthetic members.
Six bursts of 24 simultaneous handler tasks race duplicate requests per
member. SQLite calls use a bounded executor. A blocking adapter in one
thread runs the original ordered search pipeline and its replaceable child.
The 1.5 s burst limit includes event dispatch, all lookup replies and XP.
No database responsibilities move to the child.

* Real Ledger voice and screen-share awards use stable event IDs. Replays
  use a voice clock 301 seconds later, including after reopening the ledger.
  Totals, weekly points, individual receipts and fresh-event control must match.
* Real WelcomeReminders queue, claim, reservation and completion use a private
  SQLite database. Eligibility and card preparation are fixtures. Twelve
  sends are held in flight across admission and fallback. Trials alternate
  insertion order and verify the full set of recipients. Duplicate scheduling
  and queue consumers must not send again during or after the switch.
  Per cohort four are confirmed, four accepted with the ACK lost, and four
  cancelled before acceptance. Unconfirmed or reserved notifications require
  review. At most one attempt can still mean no delivery.
* The control exercises a worker switch within a surviving owner, not a
  process restart of that owner. No live roles, notices or member data.

## Automatic recovery after abrupt owner exit

Run python3 -IB tests/handoff_lab/recovery.py local with the pinned dependencies.
The PR job runs the linux variant in a third isolated container. Each case
starts on fresh temporary storage. The supervisor kills only its own owner
at a pipe barrier. It waits for SIGKILL and checks the databases before
another interpreter can modify them. XP-writing crashes require a nonempty
WAL. A second crash during reminder recovery changes only the notice database.

The isolated adapter in restore.py requires a single owner and a surviving
sender. The new owner drains before accepting new work. Recovery reads the
original SQLite files without asking the supervisor which operations to redo.

* Persist an already eligible voice and screen-share pair before either award.
  Use the existing Ledger with the original keys and time. Mark the intent done
  only after both event receipts match the member, source and timestamp.
  Keep the mapping in both directions for the lifetime of the fixture. Reusing
  either key with changed data must fail, even after completion. Unpaired
  historical awards cannot establish new pairs. No production retention
  policy or migration is implied.
  Conflicts and missing receipts stop processing. This fixture uses a fixed
  preview policy. Events lost before the intent commits cannot be reconstructed.
* The normal reminder queue rechecks eligibility. Record the complete identity
  of each prepared reminder before reservation. A separate sender in the
  supervisor durably claims the matching reservation before external delivery.
  It finishes outstanding work before another owner starts. The fake transport
  counts every acceptance and never deduplicates. Recovery cannot query it.
  Missing evidence or a started send requires review. A failure of the sender
  itself between claiming and delivery can still mean a missed reminder.

| Abrupt exit or control | Expected outcome without event injection |
| --- | --- |
| Journal committed, voice open, voice committed, share open or share committed | Recover from 0, 25 or 26 to exactly 26 with original receipts, cooldown and week |
| Checking, reserved or immediately before handoff | Recheck eligibility and deliver once |
| Verification recorded while owner down | Skip the reminder |
| Legacy reservation without dispatch evidence | Hold for review without sending |
| Sender active, accepted before ACK, timeout recorded | One acceptance and no resend, held for review |
| Confirmed | Preserve sent state and one acceptance |

The journaled and reserved cases also kill the first recovering process
after voice commit and during the next eligibility check respectively.
Each case requires two successful cold starts. On both, the supervisor checks
the recovered balances and notifications **before** allowing duplicate input.
Only afterwards do duplicate journal entries, four concurrent late retries,
duplicate scheduling and fresh work test idempotence and liveness.

Elapsed recovery time includes interpreter startup, the simulated Gateway
heartbeat ACK, Linux memory padding and the automatic drain, ending before
the supervisor's independent checks. This is a lab adapter only. It relies
on retained storage and does not measure Fly restart scheduling, Discord
delivery, machine replacement, sender loss, cross-host failover or power loss.

## Sender death and receipt reconciliation

Run python3 -IB tests/handoff_lab/sender.py local. A fourth sequential Linux
container runs this scenario under the same limits. The sender is a fresh
child running the real reminder queue against synthetic eligibility and
transport. The supervisor kills it with SIGKILL at a specific barrier, waits
for exit, then starts two new interpreters. Three cases interrupt recovery
itself. No child receives a case name, expected outcome or delivery count.

This trial explicitly assumes a **cooperating receiver** on surviving storage.
The receiver is a separate SQLite database in the supervisor. An acceptance
means one durable entry in that inbox. It says nothing about a person reading
a message, push notifications, or support for this protocol on Discord.

1. Reserve through the existing queue. Obtain an empty receiver ticket and
   commit its identity in the sender's claim transaction before transmission.
2. At the receiver, accepting a submission and recording the delivery ID are
   atomic. Resolving an open ticket permanently seals it against late packets.
   The two operations serialize, including when raced on separate connections.
3. On restart, reconcile active tickets before processing pending reminders.
   Bind every decision to guild, member, join time, original welcome message,
   destination channel and ticket. Persist a matching positive receipt with
   the local sent state. A confirmed seal allows another eligibility check
   before a new attempt. Unknown status or invalid evidence stays under review.
4. Compare every raw submit attempt with the independent inbox and the
   sender's durable status after each complete restart. A delayed packet
   may arrive before resolution or after a replacement. In the latter case
   two submissions must produce one acceptance and one explicit rejection.

The lab also covers re-verification, missing evidence, temporary and persistent
unavailability, wrong identity fields, a malformed delivery ID and an old seal
returned for a later ticket. Recovery time includes interpreter startup and
Linux memory padding through queue drain, excluding failure detection and the
observer's final audit. No receiver service, new timer or credentials are
installed. The earlier surviving-sender experiment remains a separate control.
Do not translate a missing Discord response into a definitive seal.

## Discord receipt limits and one-shot alternative

The previous trial requires an atomic receiver seal. Discord's public Bot
[Create Message](https://docs.discord.com/developers/resources/message#create-message)
returns a message and supports short-term, same-author nonce deduplication.
The documented interval is only a few minutes, with no exact TTL. Neither a
permanent seal nor a recipient read receipt is specified there or in
[Gateway events](https://docs.discord.com/developers/events/gateway-events#message-create).
[Resume](https://docs.discord.com/developers/events/gateway#resuming) can
replay events when successful. Missing events prove nothing. A
[known message lookup](https://docs.discord.com/developers/resources/message#get-channel-message)
requires permissions and an ID. A 404 cannot distinguish deletion from
non-creation. Positive evidence establishes creation, not a push or read.

Run python3 -IB tests/handoff_lab/discord_proof.py local. The fifth Linux
container uses the locked discord.py and aiohttp with an unauthenticated
loopback HTTP server. Each child has its own fixture and real reminder queue.
The card and eligibility are synthetic. The SDK serializes TextChannel.send,
handles HTTP retries, parses injected MESSAGE_CREATE payloads and performs
targeted fetch_message calls. No Gateway login, history scan or external network.

* Two controls return HTTP 502 after creating a message. The real SDK
  retries. The fixture either remembers the nonce or treats it as expired.
  Both return success but only the former creates one message. This is a
  counterexample to an indefinite guarantee, not evidence of a Discord incident.
* The alternative limits a single reminder operation to one HTTP POST using
  an operation-local aiohttp trace. No change to global production retries.
  A 429 respects the SDK delay but the lab conservatively declines a second
  attempt. Redirects are blocked. Fewer duplicates can mean missed sends.
* Match a direct response, a matching Gateway nonce, or a targeted fetch of
  an already captured ID. Match bot author, channel, guild, member and the
  original welcome link. The SDK binds the requested channel when constructing
  a REST Message. Check the raw channel ID and any supplied guild ID before
  constructing it, for sends and lookups. An omitted guild ID is allowed for
  the known channel. A fetch need not contain the original nonce.
  Persist only synthetic IDs in local SQLite. Conflicting, missing and
  mismatched evidence stays under review, including after duplicate queue
  checks. No evidence ever authorizes resending. The sent flag in this
  experiment means creation evidence only.
* This test reopens SQLite connections and checks duplicate input. Process
  crashes are exercised separately above. The adapter, callback wiring,
  fixed fixture identities and test-only session injection are not production
  integration. The real Bot continues to use its existing reminder flow.

## One submission, bounded deferral and delayed evidence

Run python3 -IB tests/handoff_lab/single_submit.py local. The sixth container
compares the one-POST control against an alternative on the same nine synthetic
timelines. Each wake runs a new interpreter with three competing queue
consumers sharing a single reminder in a private SQLite directory. The local
HTTP receiver survives the sender exits. These are orderly restarts. Separate
experiments above cover abrupt termination.

- Before reservation only, persist the end of a known cooldown or outage.
  Reopen the database before and after the gate, then run the real reminder
  queue with synthetic eligibility. Recheck after waiting. Skip revoked or
  expired work. Ten seconds of pause and a thirty-second deadline are fixture
  times relative to the original due time. There is no live health probe.
- Once reserved, never re-arm the notification. The SDK trace limits the send
  to one POST even after an unexpected 429, redirect or ambiguous 502. This
  can still lose a notification, including a crash between reserve and send.
- Replay synthetic Gateway events through the SDK parser. Deduplicate by
  message ID, fail closed on conflicting IDs and require matching evidence.
  Only when a response ID was already saved, allow one targeted GET and,
  after a timeout or server error, one more no sooner than five fixture seconds
  later. Charge the read budget before I/O. Denied, missing or mismatched
  results never authorize another read or send. No channel history scans.
- Compare server creations separately from locally confirmed creations.
  Additional cases cover revoked eligibility, expiry, conflicting receipts,
  persistent read failure, forbidden and missing messages. Counters are
  deterministic outcomes on selected fixtures, not reliability estimates.

No production code, storage schema, recipient choices, permissions or SDK
defaults change. Live availability signals, clocks, recipient devices,
production queue fairness and Discord service behavior are outside this lab.

## Unexpected disconnects and a multi-reminder queue

Run python3 -IB tests/handoff_lab/queue_faults.py local. The seventh container
uses the same real SDK and welcome delivery method, a separate lab-only
SQLite dispatcher and synthetic eligibility. No new production retry path.
A child sender exits before its successor opens the surviving store.

- The receiver first owns a bound but non-listening loopback socket on Linux.
  On macOS the first phase uses a closed port because a bound socket may
  instead time out. Any unexpected successful connection aborts before HTTP.
  Only a single fresh connection attempt to this exact local destination,
  ECONNREFUSED and zero HTTP headers qualify for a durable second connection
  slot. Consume it in the same transaction as claiming the item. Recheck
  eligibility. Exercise an unprotected control, recovery, revocation and a
  second refusal. Five fixture seconds are a simulated delay. A crash before
  recording evidence can still lose a reminder. A timeout is not a refusal.
- For two fully received POSTs, abort TCP before responding. The receiver
  creates one message and drops the other. Both stay unconfirmed without a
  second POST. A separate synthetic pull-only helper lets an eligible owner
  view the original card link without confirming or repeating a push. This
  requires the exact current membership and card, positive view permission
  and a live fixture window. No new Discord UI or real permission checks.
- One queue, one SDK client and one shared simulated route with spare quota.
  Withhold a response while twelve other items wait, comparing serial
  processing with four async consumers. For the parallel test, only release
  the other consumers once the first request is blocked. Finally withhold
  four responses until local deadlines release the slots. Count committed
  peers before releasing the receiver and check every per-member wire count
  again after duplicate scheduling. The serial observation is a 50 ms
  snapshot. The 600 ms saturation deadline is for this fixture only.
  Saturated workers still cause bounded waiting. No claim of progress during
  a shared network outage, an exhausted SDK bucket or a global rate limit.
- New phase, after the cold sender has fully exited, is the sole queue owner.
  No simultaneous writers across deployments, OS crash or new recovery for
  ambiguous POSTs is assumed. Fixture timings are not service latency.

## Global 429, long outage and a paced backlog

Run python3 -IB tests/handoff_lab/backlog.py local. The eighth lab uses
one disposable SQLite queue, separate sender processes, an independent
loopback receiver and the pinned SDK. No changes to the live queue or Bot.

* One real refused TCP handshake precedes a **simulated** twelve-hour
  connectivity outage. Four cohorts of 256 arrive, each enqueued twice.
  Connectivity is a supervisor signal. No busy retry loop or real network
  outage is involved. Ages use a fixture clock, with an illustrative eight
  hour lifetime past the due time. Recheck original identity and eligibility
  before submitting. Reject expired and revoked work.
* Inject two [Discord global 429](https://docs.discord.com/developers/topics/rate-limits)
  responses. Persist the longer of the header and JSON delays. The supervisor
  terminates the first active sender via an injected abrupt exit during the
  SDK wait and automatically starts its successor against the surviving store.
  Assert that both a second HTTP route and the reminder queue respect the
  persisted deadline. A second global response arrives mid-drain. The
  second response body is delayed by 200 ms while other workers are active.
  Persist a hold before waiting for the body. A separate child exits just
  after recording that hold. Without a verified deadline the queue stays
  closed on restart. The receiver measures monotonic arrivals. A shorter
  pause cannot shorten an earlier one. Invalid global evidence holds the gate
  closed in six isolated cases.
* Feed sixteen new reminders during recovery. Pace POST admission at a test
  interval of 30 ms with four consumers. Replay all keys after draining and
  reconcile each sender state against the receiver's own acceptance ledger.
  A rejected POST still consumes its one allowed submission. In particular,
  the rest of the queue resumes but the two 429 reminders stay under review.
  Two more POSTs lose their response, with opposite receiver outcomes.
  No second submission or unverified success is permitted.
* These timings, a fixed wall clock for cooldown persistence across processes,
  the availability signal and the expiry policy are lab assumptions. The
  two routes are controlled fixtures. This does not verify real Discord
  quotas, clock jumps, other Bot routes, push delivery, or twelve hours of
  sustained load. No actual user data, roles, messages or credentials.

### One bounded extra attempt after the baseline

Keep the four unconfirmed results above as an assertion **before** restarting
the sender. The next phase of the same eighth container tests a different
policy on the surviving synthetic DB. There is no backfill of real reminders.

* Record a ticket only after a parsed global refusal or a connection error
  after headers were sent. Bind it to the original queue key and serialized
  SDK payload. The single-author receiver and channel are fixed. Keep the
  SDK wire guard and the persisted global cooldown. Race two consumers per
  ticket under SQLite. Spend the only extra attempt before handing off to
  the existing reminder checks. An interrupted retry cannot mint another.
* For uncertain transport only, opt in to the loopback receiver's declared
  same-author nonce guarantee. Check the same supervisor epoch and monotonic
  age under 30 seconds at claim and again after waiting to send. The model
  keeps each nonce for 60 seconds. Neither figure is a Discord guarantee.
  Outside this controlled assumption use the earlier one-shot policy.
  The sender receives no indication of which lost reply actually committed.
* Expect three new creations and one previously created message returned
  by nonce. Compare each state with independent per-recipient creation and
  attempt counters. Reopen and replay the queue once more with no HTTP writes.
  Clone the synthetic sender DB before recovery and revoke eligibility for
  all pending rows on the clone. Require zero writes there as well.
  Separate state controls cover a changed owner, invalid age, disabled
  guarantee, wrong card, payload change, expiry while waiting and a second
  ambiguous failure. The last is a state transition, not a second TCP fault.

This tests process restarts under one supervisor on the same host. No
real Discord delivery, push, read status, cross-host clock continuity or
permanent exactly-once property is established. All code stays in the lab.
