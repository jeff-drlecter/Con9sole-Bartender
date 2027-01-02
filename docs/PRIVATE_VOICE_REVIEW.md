# Reviewing the last private voice report

The [ordinary cutover checklist](OPERATIONS.md#private-final-observation-beta--mandatory-for-ordinary-cutovers)
still applies. The same authorised Admin must inspect the live result and
personally confirm it. The local timer measures elapsed time only. It cannot
send a command, click a button, confirm occupancy or grant a release.

## Before the wait

- Check the single release lock, exclusive control of the existing private
  Admin session, guild, channel and Bot. Finish both earlier private checks.
  Check the approved **full deployment SHA** and actual GitHub
  `run_id.run_attempt` against the locked release. A PR head alone is insufficient.
- While building, select the official `/levels voice_check` command, page one,
  in the existing private Admin channel. Leave it unsent. Keep the channel
  and the runner's status visible. Prepare to read one new private reply and
  identify its own button. Do not search the whole history after sending.
- Prepare fresh immutable bindings per attempt in the approved operator
  session. The example uses a local Node console in the reviewed checkout.
  Keep the console out of Discord and the browser page. Never load remote
  scripts, grant new access or copy a transcript, ID list or credential.
  Rehearse with synthetic inputs before the release. If the operator setup
  cannot reliably support this flow, hold the release.

```js
const {prepareVoiceTimer} = require('./scripts/private_voice_timer.cjs')
const timer = prepareVoiceTimer(lockedSha, runAttempt)
timer.marker
```

Here `lockedSha` and `runAttempt` are previously verified strings. Prepare
the expected marker and checks ahead of time. Do not pass the expected
marker back as evidence of what appeared.

## During the wait

1. Wait for the matching runner's private confirmation request after backup
   and fingerprint comparison. A step title alone does not prove readiness.
   Confirm the session, target and selected command have not changed. Capture
   `const sample = timer.start()` immediately **before** sending the selected
   command once. Include all UI latency. Never reset the start on receipt.
2. Inspect only the fresh, private, first-page reply from the correct Bot
   to this Admin. Verify the visible revision and attempt, complete coverage
   of voice rooms and stages, zero humans, active mode, healthy Gateway,
   Ready and timer, and no failure. Require one matching confirmation button.
   Missing, ambiguous, busy or changed evidence means stop.
3. Pass that exact sample explicitly to the final timing check. Use the
   current locked full SHA, current attempt and the **actual visible marker
   line** from that reply. No mutable shared timestamp or previous closure.

```js
timer.remainingMs(sample, currentLockedSha, currentRunAttempt, visibleMarker)
```

The number is the remaining local budget at that instant. It is consumed
once. An exception, clock reversal, context loss, insufficient time for the
action or any doubt means stop. Never collect a replacement timestamp.
The operator must make a separate explicit decision and click the same
reply's button before **8,200 ms** from local start. Never schedule a click
or connect a timer result to an action. Verify the private acknowledgement
and the runner's final result separately. If either is missing, follow the
normal stop and reconciliation procedure. Do not retry on silence.

The original 10-second server cutoff starts at command entry. Keep the
15-second freshness limit, 45-second human wait, 300-second pair deadline
and each five-second automatic check. A delay can still stop the cutover.
For rollback discard the local helper and hold until an approved operator
procedure with the same controls is available. No Bot or data rollback is
needed for this helper. Offline check: `node tests/private_voice_timer.cjs`.
