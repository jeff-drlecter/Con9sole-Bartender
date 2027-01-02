"""Offline, aggregate-only retention estimates. No filesystem or deployment interface."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

HKT = timezone(timedelta(hours=8))
MIB = 1024 * 1024


@dataclass(frozen=True)
class Point:
    completed: int  # Unix seconds, oldest first
    allocated: int  # verified filesystem block bytes
    layout: int  # operator-assigned compatibility group, never a file name
    disposition: str = "hold"  # hold, unproven, or redundant


def _integer(value, minimum=1):
    if type(value) is not int or value < minimum:
        raise ValueError("Invalid integer or range.")
    return value


def _monday(stamp):
    day = datetime.fromtimestamp(_integer(stamp), HKT).date()
    return day - timedelta(days=day.weekday())


def forecast(points, *, successes, as_of, total, free, live_bytes, copy_budget):
    """Model two more backups and report capacity, never a removal list.

    successes contains one-based snapshot ordinals reconciled to the ten
    most recent distinct successful releases by an external reviewer.
    """
    points = tuple(points)
    successes = tuple(successes)
    n = len(points)
    if len(successes) != 10 or any(_integer(i) > n for i in successes) or len(set(successes)) != 10:
        raise ValueError("Require ten distinct reconciled release receipts.")
    if _integer(total) < _integer(free, 0):
        raise ValueError("Invalid volume capacity.")
    week = _monday(as_of)
    keep = set(successes) | {1, n - 3, n - 2, n - 1, n}
    weekly = {}
    allocated = 0
    prior = None
    for index, point in enumerate(points, 1):
        allocated += _integer(point.allocated)
        _integer(point.layout)
        age = (week - _monday(point.completed)).days // 7
        if point.completed > as_of or (prior and point.completed <= prior.completed):
            raise ValueError("Future, duplicate or unordered snapshots.")
        if age < 4:
            weekly[age] = index
        if prior and prior.layout != point.layout:
            keep.update((index - 1, index))
        if point.disposition not in ("hold", "unproven", "redundant"):
            raise ValueError("Invalid disposition.")
        if point.disposition == "hold":
            keep.add(index)
        prior = point
    if allocated + free > total:
        raise ValueError("Inconsistent or overlapping allocations.")
    keep.update(weekly.values())

    # A checksum alone does not prove an independent, compatible restore.
    required = 2 * _integer(live_bytes) + MIB
    cost = max(_integer(copy_budget), *(p.allocated for p in points))
    threshold = max(required, cost)
    reserve = (total * 15 + 99) // 100
    goal = max(required + cost, reserve + 2 * cost)
    options = []
    for scope in ("theoretical", "reviewed"):
        pool = [p for i, p in enumerate(points, 1) if i not in keep and
                (scope == "theoretical" or p.disposition == "redundant")]
        recovered = 0
        first = None
        for count in range(len(pool) + 1):
            available = free + recovered
            if first is None and available >= goal:
                first = count
            if count in (0, 3, first, len(pool)):
                writes = 0 if available < threshold else 1 + (available - threshold) // cost
                options.append(dict(scope=scope,
                                    count=count, retained=n-count, recovered=recovered,
                                    projected_free=available, writes=writes,
                                    reserve_after_two=available >= goal))
            if count < len(pool):
                recovered += pool[count].allocated
    return dict(preview_only=True, required=required, shortfall=max(0, required-free),
                weekly_points=len(weekly), protected=len(keep), copy_budget=cost,
                two_write_goal=goal, options=options)
