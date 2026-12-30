"""Short-lived FC choices. Only a randomised digest enters the backed-up book."""
import hashlib
import json
import logging
import math
import os
import re
import stat
import uuid

from core.json_storage import atomic_write_json
from features.plan_positions import LIMIT, POSITIONS, TTL, Selection, eligible, occurrence
from features.squad_plans import deadline

REF = 'fc_choices_v1'


def _file(path, digest):
    if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest):
        raise ValueError('Invalid private position reference')
    # Temporary material is intentionally outside the release archive. Never
    # restore a choice from a roster or a backup, even within the original TTL.
    return path.with_name(f'{path.name}.fc-{digest}.tmp')


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _rows(entries, plans):
    return [[key, uid, entry.choice, entry.expires, plans[key]['revision'], _digest(entry.occurrence)]
            for (key, uid), entry in sorted(entries.items()) if entry.choice is not None]


def _read(path, ref):
    path = _file(path, ref)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o077
            or info.st_size > LIMIT * 512):
        raise ValueError('Unsafe private position store')
    data = json.loads(path.read_bytes())
    if (not isinstance(data, dict) or data.keys() != {'nonce', 'rows'}
            or not re.fullmatch('[0-9a-f]{32}', data['nonce'])
            or _digest(data) != ref or not isinstance(data['rows'], list)
            or not 0 < len(data['rows']) <= LIMIT):
        raise ValueError('Invalid private position snapshot')
    return data


def available(book):
    """A missing or damaged committed generation must never be silently replaced."""
    positions = book.positions
    if positions.unavailable:
        return False
    if positions.ref is not None:
        try:
            _read(book.path, positions.ref)
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            positions.unavailable = True
            positions.entries.clear()
            positions.saved = []
            logging.getLogger(__name__).warning('Private position reconciliation required')
            return False
    return True


def load(path, book, now, *, margin=None):
    """Read-only. Boot skips naturally expired choices. A release must account for all."""
    if REF not in book:
        return {}, False
    data = _read(path, book[REF])
    entries, seen = {}, set()
    for key, uid, choice, expires, revision, scope in data['rows']:
        p = book['plans'][key]
        if (type(uid) is not int or uid <= 0 or (key, uid) in seen or choice not in POSITIONS
                or type(expires) not in (int, float) or not math.isfinite(expires)
                or expires > now + TTL or type(revision) is not int or revision != p['revision']
                or scope != _digest(occurrence(p))):
            raise ValueError('Unverified private position')
        seen.add((key, uid))
        if margin is not None and expires <= now + margin:
            raise ValueError('Private position expires during release')
        if margin is not None and now > deadline(p):
            raise ValueError('Stale private position')
        if expires > now and now <= deadline(p):
            if not eligible(p, uid, now):
                raise ValueError('Stale private position')
            entries[key, uid] = Selection(occurrence(p), choice, expires)
    return entries, len(entries) != len(seen)


def _sync_parent(path):
    fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def cleanup(path, keep):
    # Single PlanBook writer. A crash can leave a staged or retired file, never
    # a second authoritative snapshot. Do not sweep unrelated temporary files.
    pattern = re.escape(path.name) + r'\.fc-([0-9a-f]{64})\.tmp(?:\.[\w-]+\.tmp)?'
    for item in path.parent.glob(path.name + '.fc-*.tmp'):
        match = re.fullmatch(pattern, item.name)
        if match and (keep is None or item != _file(path, keep)) and not item.is_symlink():
            item.unlink(missing_ok=True)


def stage(path, rows):
    """Write before switching the book. A fresh nonce also hides low-entropy choices."""
    data = dict(nonce=uuid.uuid4().hex, rows=rows)
    if not data['rows']:
        return None
    ref = _digest(data)
    target = _file(path, ref)
    atomic_write_json(target, data)
    _sync_parent(path)
    return ref


def retire(path, keep):
    try:
        _sync_parent(path)
        cleanup(path, keep)
        return True
    except OSError:
        logging.getLogger(__name__).warning('Private position cleanup pending')
        return False


def restore(book):
    positions = book.positions
    positions.pending_cleanup = False
    positions.ref = book.state.get(REF)
    positions.saved = []
    try:
        if REF in book.state:
            positions.entries, expired = load(book.path, book.state, book.clock())
            positions.saved = None if expired else _rows(positions.entries, book.state['plans'])
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        # Keep the authoritative reference intact. Do not replace the roster
        # or enable a fresh picker over an unverified snapshot.
        positions.unavailable = True
        logging.getLogger(__name__).warning('Private position recovery requires reconciliation')
        return
    if book.path.exists() and next(book.path.parent.glob(book.path.name + '.fc-*.tmp'), None):
        positions.pending_cleanup = not retire(book.path, positions.ref)


def needs_cleanup(positions, kept, plans):
    return positions.pending_cleanup or positions.saved != _rows(kept, plans)


def commit(book, state, plans, selections, write):
    positions = book.positions
    if not available(book):
        if selections is not None:
            raise OSError('Private position reconciliation required')
        write(book.path, dict(state, plans=plans))
        book.state = state
        return
    kept = positions.retained(plans, book.clock(), selections) if positions.entries or selections else {}
    rows = _rows(kept, plans)
    old = positions.ref
    new = old
    if rows != positions.saved:
        try:
            new = stage(book.path, rows)
        except OSError:
            positions.pending_cleanup = True
            raise
    updated = state.copy()
    updated.pop(REF, None)
    if new:
        updated[REF] = new
    try:
        write(book.path, dict(updated, plans=plans))
    except OSError:
        if new != old:
            positions.pending_cleanup = not retire(book.path, old)
        raise
    book.state, positions.entries, positions.ref = updated, kept, new
    positions.saved = rows
    if old != new or positions.pending_cleanup:
        positions.pending_cleanup = not retire(book.path, new)
