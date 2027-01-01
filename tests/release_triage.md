# Offline release triage

Run `python -B tests/release_triage.py < snapshot.json` locally on **one** sanitized
record. Keep inputs private and outside the checkout. The reader has no release,
lock, network or platform client. It cannot authenticate inputs, grant approval,
tell whether a person is still present, or consume an attempt. Never connect its
output or exit status to a workflow. Rereading the same input only prints a label.

## Before a release

Use `{"queue": {...}}` with these fields from the existing case and independent
source checks. Use complete lowercase Git SHAs. Missing evidence awaiting work is
explicitly `null`. If a source cannot be verified, stop. Never invent an expiry.

- `scope` contains `version` (PR number string `pr`, `base`, `head`, tested `tree`), observed
  `main`, and `round`. Use `premerge` while main equals base. For a separately
  authorized retry use the exact proposed `run_id.attempt` and verified merged
  main. Check the merge tree against the reviewed tree at source.
- `activity` must be `unstarted` for that scope. Any in-flight, consumed,
  completed or uncertain attempt requires reconciliation.
- `ci` and `review` each contain `scope` (the version object only), `state`
  (`passed`), and `since`, `until` (source validity window in integer Unix
  seconds, end exclusive). For still-applicable, independently verified CI or
  review with no expiry, use `"validity":"version"` instead of both timestamps.
- `approval` and `onsite` require both timestamps and bind the **whole** scope.
  Only current `unused` authorization and `authorized_admin_present` respectively
  can be reported. Presence means available to perform the required live checks.

The first pending step is `WAIT_ENGINEERING`, `WAIT_APPROVAL` or `WAIT_ONSITE`.
`HANDOFF_FOR_LIVE_CHECKS` only points to the existing [operator checklist](../docs/OPERATIONS.md#private-final-observation-beta--mandatory-for-ordinary-cutovers).
Recheck original sources and all gates there. Never wait under a lock for a person.

## After a release attempt

Use `{"outcome": {"expected": ..., "job": ..., "local": ...}}`.

- `expected` contains the intended `target` SHA and `attempt` string (run ID,
  dot, attempt number). Use the corresponding terminal deploy job. Project only
  these fields from its archived GitHub job metadata, without logs or actors:

```jq
{name,run_id,run_attempt,head_sha,status,conclusion,
 steps:[.steps[] | select(.number >= 11 and .number <= 16) | {name,status,conclusion}]}
```

- `local` contains its own `target`, `attempt`, `before`, `after` and `observation`.
  Both readings contain `image`, `runtime` and `active` SHA. Use `preflight_no_dispatch`
  or `manual_no_dispatch` only with explicit pre-dispatch stop evidence. A timeout
  or unchanged image alone cannot establish this. Use `verified` for confirmed
  post-switch readings. A feature can change while the image stays put.

`HOLD_RECONCILE` (exit 2) means conflicting or incomplete evidence. Preserve
any existing lock pending reconciliation. All other labels (exit 0) are reports
only. No label proves product acceptance or permits retry, rollback or lock release.
Run the synthetic cases with `python -B -m unittest discover -s tests -p test_release_triage.py`.
