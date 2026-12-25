# Single-machine worker handoff lab

Run python3 -IB tests/handoff_lab/run.py local for the socket-pair control.
The PR-only workflow checks out the candidate SHA. Its standard Ubuntu VM runs
the same lab over **one loopback TCP connection** in a network-isolated Python
container. Only the three test scripts and four public source files are mounted.
The workload extracts the menu lookup functions, labels and locale mappings.
No Discord session, Bot startup, shared state, production volume or credentials.

A stays in the connection owner. Every trial starts a fresh B with a bounded
cache and requires the full set of 24 public fixtures to match before routing.
Single-flight reads continue on A for the first cycle. Admission may wait up
to 550 ms at the boundary. After admission a 200 ms request deadline, wrong
response or worker exit disables B and recomputes that read on A. The harness
checks every response ID, result, expected route and failure reason, including
the first request after each fault. The final healthy trial proves recovery.
Stopping the owner must give EOF. Retrying writes this way would be unsafe.

The Linux run checks cgroup v2 (one CPU quota, 256 MiB, zero swap), adds
synthetic resident padding toward 180 MiB, and requires >=175 MiB before the
load. It rejects memory pressure events, peak above 216 MiB and any request
taking one second or more. Six cycles per trial, no concurrent clients.
All processes, including the local client, share the limit. This is neither
a Fly performance estimate nor proof of uninterrupted machine replacement,
Discord heartbeats, database migration or exactly-once side effects.
No production code depends on this lab. Close the draft to retire it.
