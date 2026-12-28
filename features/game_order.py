"""One batch per reviewed snapshot. Only a trusted maintenance caller can supply live I/O."""
from dataclasses import dataclass
import json
import os
from pathlib import Path

from core.game_order import Channel, preview, require, validate_snapshot


@dataclass(frozen=True)
class Inspection:
    guild: int
    fresh: tuple[Channel, ...]
    cached: tuple[Channel, ...]
    manageable: frozenset[int]
    temporary: frozenset[int]
    idle: bool
    authorized: bool


def verify(state, catalog, expected, targets):
    require(state.guild == catalog.guild and state.authorized is True and state.idle is True,
            "missing maintenance authority or idle evidence")
    validate_snapshot(catalog, state.fresh)
    validate_snapshot(catalog, state.cached)
    require(tuple(sorted(state.fresh)) == tuple(sorted(state.cached)) == expected,
            "incomplete readback or external drift")
    # Fixed voice entrances, including the lounge, must never be temporary rooms.
    entrances = {c.id for c in expected if c.parent == catalog.voice}
    require(targets <= state.manageable and (targets | entrances).isdisjoint(state.temporary),
            "unmanageable or temporary channel")


def record_once(path, value):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600), "w") as stream:
        stream.write(value)
        stream.flush()
        os.fsync(stream.fileno())
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


async def execute(catalog, policy, baseline, *, approval, inspect, send_once, journal: Path, reverse=False):
    """Rebuild the diff, fence retries and reconcile even a lost reply. Never auto-rollback.

    inspect() must obtain current lock/approval/idle evidence and two complete views.
    send_once(guild, rows) must issue one request without retries and confirm success with True.
    The protected original snapshot and reviewed plan must already be retained.
    """
    plan = preview(catalog, policy, baseline)
    changes = plan.changes(reverse=reverse)
    if not changes:
        return "unchanged"
    direction = "restore" if reverse else "apply"
    require(approval == f"{direction}:{plan.fingerprint}", "approval does not match this batch")
    require(journal.is_dir() and not journal.is_symlink() and journal.stat().st_uid == os.getuid()
            and not journal.stat().st_mode & 0o077, "private journal required")
    original = journal / (plan.fingerprint + ".applied")
    if reverse:
        require(original.is_file() and not original.is_symlink()
                and original.read_text() == "apply:" + plan.fingerprint, "no confirmed application")
    before, after = (plan.after, plan.before) if reverse else (plan.before, plan.after)
    targets = frozenset(i for _, ids in plan.sections for i in ids)
    verify(await inspect(), catalog, before, targets)
    record_once(journal / (plan.fingerprint + "." + direction),
                json.dumps(dict(approval=approval, before=[vars(c) for c in before], changes=changes)))
    try:
        confirmed = await send_once(catalog.guild, changes)
    except Exception as exc:
        # Transport errors include failures after Discord accepted the edit.
        verify(await inspect(), catalog, after, targets)
        raise RuntimeError("target observed after transport error; reconcile without retry") from exc
    verify(await inspect(), catalog, after, targets)
    require(confirmed is True, "response not confirmed; reconcile without retry")
    if not reverse:
        record_once(original, approval)
    return "restored" if reverse else "applied"
