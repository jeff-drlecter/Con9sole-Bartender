# Offline retention forecast (Beta)

Use this calculator to compare capacity scenarios before scheduling maintenance.
It does not inspect a volume, choose paths, grant removal rights or change the
[release policy](OPERATIONS.md). Do not use its counts as deletion instructions.

## Reconciled input

Supply a frozen, oldest-first inventory of completed snapshots. Use whole Unix
seconds and reject ties. Match the latest ten successful deployments to their
actual pre-cutover snapshots using the backup and release receipts. Pass their
one-based positions as `successes`. A manifest target alone cannot establish
success. Stop if receipts or prior recovery evidence are incomplete.

Classify compatible layouts offline using store sets, schema versions and
data-format boundaries. Give each a positive integer label. The preview
protects both sides of each change, the oldest point, the latest four, the
ten receipts and the latest point in each of the current and preceding three
Hong Kong calendar weeks starting Monday. Missing weeks stay missing.

Use the default `hold` for migration and rollback anchors, unsettled retries,
unique recovery paths and any unknowns. Use `unproven` for hypothetical
savings only. Mark a point `redundant` only after independent, compatible
restore evidence and a separate retained alternative have been verified.
Per-store checksums alone cannot prove this. The calculator trusts these
classifications and cannot infer them from file sizes.

## Example with synthetic data

Run from the repository root with Python 3.11 or 3.13.

```python
from scripts.backup_retention_preview import MIB, Point, forecast

now = 1800000000
rows = [Point(now - (24-i)*3600, MIB, 1, "unproven") for i in range(24)]
result = forecast(rows, successes=range(15, 25), as_of=now, total=100*MIB,
                  free=10*MIB, live_bytes=5*MIB, copy_budget=MIB)
print(result)
```

Use allocated file blocks in bytes for each snapshot and the release writer's
eligible logical bytes for live storage. Budget at least the largest observed
copy, with an explicit allowance for growth. The estimator reports the current
gap against twice the live bytes plus 1 MiB. It compares zero, three when
available, the first prefix projected to leave 15% after two writes, and the
full eligible pool. Each write must meet the initial threshold and fit the
whole budgeted copy. A zero writer shortfall alone cannot guarantee a write. Estimates
assume fixed live size and no other writes or automatic pruning. Count failed
deployments that made backups too. The theoretical scenario includes unproven
points. Only caller-attested redundant points enter the reviewed scenario.

## Operational limits

Rebuild estimates after any inventory, usage or version change. Both existing
automatic pruning passes still use chronological order. They do not enforce
these proposed protections. Before introducing a new retention policy, review
both passes together, preserve the release and backup locks, recheck protected
and candidate manifests under lock, and stop on any discrepancy. Do not reset
a claim, manufacture a target or use a release retry to recover space. A
separate scoped approval is required for any maintenance. To withdraw this
preview, stop using it. It has no state or runtime hook.
