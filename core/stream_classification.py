"""Classify verified Twitch profiles and rehearse roster changes on offline fixtures."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import re

from core.stream_subscriptions import identity
from core.twitch_alerts import MAX_STREAMERS

_PREFIX = '家用夠の'
_GROUPS = ('member', 'partner')
_LOGIN = re.compile(r'[a-z0-9_]{1,25}')
_REVISION = re.compile(r'[0-9a-f]{24}')


def classify(display: object) -> str | None:
    if not isinstance(display, str) or not 1 <= len(display) <= 100:
        return None
    if display != display.lstrip() or not display.replace('\u3000', ' ').isprintable():
        return None
    return 'member' if display.startswith(_PREFIX) else 'partner'


def _identity_values(row: dict) -> tuple:
    """Read identity hints from the binding and preserved delivery snapshots."""
    pending = row.get('pending')
    reserved = pending.get('stream') if isinstance(pending, dict) else pending
    snapshots = (row.get('stream'), row.get('verified_stream'), reserved)
    return (row.get('twitch_id'), *(
        stream.get('user_id') if isinstance(stream, dict) else stream for stream in snapshots
    ))


def _verified_entry_id(entries: dict, login: str) -> str | None:
    if not isinstance(login, str) or not _LOGIN.fullmatch(login):
        return None
    row = entries.get(login)
    if not isinstance(row, dict):
        return None
    if row.get('identity_issue') or row.get('group') not in _GROUPS:
        return None
    twitch_id = identity({'user_id': row.get('twitch_id')})
    if not twitch_id or any(value not in (None, '', twitch_id) for value in _identity_values(row)):
        return None
    for other, other_row in entries.items():
        if other == login:
            continue
        if isinstance(other, str) and other.strip().lower() == login:
            return None
        if isinstance(other_row, dict) and twitch_id in _identity_values(other_row):
            return None
    return twitch_id


def _profile_group(login: str, twitch_id: str | None, user: object) -> str | None:
    if twitch_id and isinstance(user, dict) and user.get('id') == twitch_id and user.get('login') == login:
        return classify(user.get('display_name'))
    return None


def refresh_group(state: dict, login: str, user: object) -> str | None:
    """Use an already verified batch response while the caller holds the roster lock."""
    entries = state['entries']
    group = _profile_group(login, _verified_entry_id(entries, login), user)
    if group is not None:
        entries[login]['group'] = group
    return group


def refresh_observed(state: dict, login: str, profiles: dict, stream: dict | None) -> str | None:
    """Reconcile this poll before deciding the destination. A failed check is not a missing check."""
    profile = profiles.get(login)
    if stream is not None:
        live = dict(id=stream.get('user_id'), login=stream.get('user_login'), display_name=stream.get('user_name'))
        if login in profiles and (not profile or any(profile.get(k) != v for k, v in live.items())):
            return None
        profile = live
    return refresh_group(state, login, profile) if profile else None


@dataclass(frozen=True)
class GroupChange:
    login: str
    twitch_id: str
    version: tuple
    before: str
    after: str


@dataclass(frozen=True)
class Preview:
    unchanged: int
    upgraded: int
    downgraded: int
    pending: int
    total: int
    changes: tuple[GroupChange, ...]


def _version(row: dict) -> tuple | None:
    revision, binding = row.get('revision'), row.get('binding_id')
    owner = row.get('owner_id')
    if revision is not None and (not isinstance(revision, str) or not _REVISION.fullmatch(revision)):
        return None
    if owner is not None:
        if type(owner) is not int or owner <= 0 or not isinstance(binding, str) or not _REVISION.fullmatch(binding):
            return None
    elif binding is not None or revision is None:
        return None
    return revision, binding, owner


def _fixture_profiles(ids: tuple[str, ...], fetch_users) -> dict:
    profiles = []
    for offset in range(0, len(ids), MAX_STREAMERS):
        batch = ids[offset:offset + MAX_STREAMERS]
        try:
            response = fetch_users(batch)
        except (OSError, RuntimeError, ValueError):
            continue
        data = response.get('data') if isinstance(response, dict) else None
        if not isinstance(data, list) or any(
            not isinstance(user, dict) or user.get('id') not in batch
            or not isinstance(user.get('login'), str) or not _LOGIN.fullmatch(user['login'])
            for user in data
        ):
            continue
        profiles.extend(data)
    id_counts = Counter(user['id'] for user in profiles)
    login_counts = Counter(user['login'] for user in profiles)
    return {user['id']: user for user in profiles
            if id_counts[user['id']] == 1 and login_counts[user['login']] == 1}


def preview(state: dict, fetch_users) -> Preview:
    """Read every fixture row, with injected Helix-shaped responses keyed by fixed ID."""
    entries = state['entries']
    entry_ids = {login: _verified_entry_id(entries, login) for login in entries}
    profiles = _fixture_profiles(tuple(sorted({tid for tid in entry_ids.values() if tid})), fetch_users)
    unchanged = upgraded = downgraded = pending = 0
    changes = []
    for login in sorted(entries, key=str):
        twitch_id = entry_ids[login]
        group = _profile_group(login, twitch_id, profiles.get(twitch_id))
        if group is None:
            pending += 1
            continue
        row = entries[login]
        if group == row['group']:
            unchanged += 1
            continue
        version = _version(row)
        if version is None:
            pending += 1
            continue
        changes.append(GroupChange(login, twitch_id, version, row['group'], group))
        if group == 'member':
            upgraded += 1
        else:
            downgraded += 1
    return Preview(unchanged, upgraded, downgraded, pending, len(entries), tuple(changes))


def _compare_and_swap(state: dict, changes: tuple[GroupChange, ...], *, rollback: bool) -> tuple[GroupChange, ...]:
    entries = state['entries']
    changed = []
    for change in changes:
        before, after = (change.after, change.before) if rollback else (change.before, change.after)
        if _verified_entry_id(entries, change.login) != change.twitch_id:
            continue
        row = entries[change.login]
        version = _version(row)
        if version is not None and version == change.version and row['group'] == before:
            row['group'] = after
            changed.append(change)
    return tuple(changed)


def apply_preview(state: dict, plan: Preview) -> tuple[GroupChange, ...]:
    """Apply the reviewed changes to a fixture and return only successful writes."""
    return _compare_and_swap(state, plan.changes, rollback=False)


def rollback_preview(state: dict, applied: tuple[GroupChange, ...]) -> tuple[GroupChange, ...]:
    """Restore only exact matching rows in the receipt returned by apply_preview."""
    return _compare_and_swap(state, applied, rollback=True)
