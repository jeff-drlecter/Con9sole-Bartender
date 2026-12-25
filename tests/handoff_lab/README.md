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
