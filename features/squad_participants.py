"""Per-card participant snapshots; never confuse attendance with subscriptions."""
from __future__ import annotations

import json
import time

from core.sqlite_storage import connect_sqlite, initialize_once
from core.storage_paths import STATS_DB


@initialize_once
def initialize():
    with connect_sqlite(STATS_DB) as conn:
        conn.execute('''CREATE TABLE IF NOT EXISTS squad_participant_snapshots (
            message_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL, names TEXT NOT NULL, legacy TEXT NOT NULL)''')
        conn.execute("""CREATE TABLE IF NOT EXISTS squad_reunion (
            message_id INTEGER NOT NULL REFERENCES squad_participant_snapshots(message_id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL, until INTEGER NOT NULL, enabled INTEGER NOT NULL,
            revision INTEGER NOT NULL, PRIMARY KEY(message_id,user_id))""")
        conn.execute("CREATE INDEX IF NOT EXISTS squad_reunion_expiry ON squad_reunion(until)")
        conn.execute("""CREATE TABLE IF NOT EXISTS squad_thanks (
            message_id INTEGER NOT NULL REFERENCES squad_participant_snapshots(message_id) ON DELETE CASCADE,
            sender_id INTEGER NOT NULL, recipient_id INTEGER NOT NULL,
            created_at INTEGER NOT NULL, CHECK(sender_id<>recipient_id),
            PRIMARY KEY(message_id,sender_id,recipient_id))""")


def prune_reunions():
    initialize()
    with connect_sqlite(STATS_DB) as conn:
        return conn.execute('DELETE FROM squad_reunion WHERE until<=?', (time.time(),)).rowcount


def reunion(source, until, *, change=None):
    """Only mutual opt-ins on this exact footprint. Keep withdrawal revision until cutoff."""
    from features.squad_plans import tonight_end
    initialize()
    with connect_sqlite(STATS_DB) as conn:
        conn.execute('BEGIN IMMEDIATE')
        now = time.time()
        conn.execute('DELETE FROM squad_reunion WHERE until<=?', (now,))
        row = conn.execute('SELECT names FROM squad_participant_snapshots WHERE message_id=? AND guild_id=? AND channel_id=?',
                           (source.message, source.guild, source.channel)).fetchone()
        people = json.loads(row[0]) if row else {}
        if until != tonight_end(now) or str(source.owner) not in people:
            raise ValueError('Expired or unavailable footprint')
        key = (source.message, source.owner)
        old = conn.execute('SELECT enabled,revision FROM squad_reunion WHERE message_id=? AND user_id=?', key).fetchone()
        enabled, revision = old or (0, 0)
        if change is not None:
            expected, wanted = change
            if expected == revision and enabled != wanted:
                enabled, revision = int(wanted), revision + 1
                conn.execute("""INSERT INTO squad_reunion VALUES(?,?,?,?,?)
                    ON CONFLICT(message_id,user_id) DO UPDATE SET
                    enabled=excluded.enabled, revision=excluded.revision, until=excluded.until""",
                    (*key, until, enabled, revision))
        others = set()
        if enabled:
            others = {uid for uid, in conn.execute(
                'SELECT user_id FROM squad_reunion WHERE message_id=? AND user_id<>? AND enabled=1 AND until=?',
                (*key, until)) if str(uid) in people}
        return bool(enabled), revision, others


def save(message_id, guild_id, channel_id, names):
    initialize()
    legacy = [str(name) for uid, name in names.items() if not str(uid).isdecimal()]
    names = {str(uid): str(name) for uid, name in names.items() if str(uid).isdecimal()}
    with connect_sqlite(STATS_DB) as conn:
        conn.execute('''INSERT INTO squad_participant_snapshots VALUES(?,?,?,?,?)
            ON CONFLICT(message_id) DO UPDATE SET names=excluded.names,legacy=excluded.legacy
            WHERE guild_id=excluded.guild_id AND channel_id=excluded.channel_id''',
            (message_id, guild_id, channel_id, json.dumps(names, ensure_ascii=False), json.dumps(legacy, ensure_ascii=False)))


def preserve_legacy(message_id, guild_id, channel_id, lines):
    """Keep historical display text without guessing user IDs from old names."""
    initialize()
    with connect_sqlite(STATS_DB) as conn:
        conn.execute('INSERT OR IGNORE INTO squad_participant_snapshots VALUES(?,?,?,?,?)',
            (message_id, guild_id, channel_id, '{}', json.dumps(lines, ensure_ascii=False)))


def get(message_id, guild_id, channel_id):
    initialize()
    with connect_sqlite(STATS_DB) as conn:
        row = conn.execute('''SELECT names,legacy FROM squad_participant_snapshots
            WHERE message_id=? AND guild_id=? AND channel_id=?''',
            (message_id, guild_id, channel_id)).fetchone()
    return dict(names=json.loads(row[0]), legacy=json.loads(row[1])) if row else None


def compact_legacy(embed):
    """Return names removed from an old embed so callers can save before editing."""
    legacy, lines = [], []
    for line in (embed.description or '').splitlines():
        if line.startswith('👥 ') and ' · ' in line:
            heading, names = line.split(' · ', 1)
            if names and not names.startswith('按「本局參與者」'):
                legacy.append(names)
                lines.append(heading + ' · 按「本局參與者」查看')
                continue
        lines.append(line)
    if embed.description is not None:
        embed.description = '\n'.join(lines)
    for index in reversed(range(len(embed.fields))):
        field = embed.fields[index]
        if field.name in {'一齊玩過', '一起玩過', '參與成員', '本局參與者'}:
            legacy.append(field.value)
            embed.remove_field(index)
    return legacy


def thanks(source, recipient=None):
    created, sent, received = thanks_many(source, () if recipient is None else (recipient,))
    return bool(created), sent, received


def thanks_status(source):
    """Read one consistent receipt snapshot; refreshing never calls a writer."""
    initialize()
    with connect_sqlite(STATS_DB) as conn:
        conn.execute('BEGIN')
        row = conn.execute(
            'SELECT names FROM squad_participant_snapshots WHERE message_id=? AND guild_id=? AND channel_id=?',
            (source.message, source.guild, source.channel)).fetchone()
        people = json.loads(row[0]) if row else {}
        if str(source.owner) not in people:
            raise ValueError('Unavailable participant')
        return _thanks_counts(conn, source, people)


def _thanks_counts(conn, source, people):
    sent = {uid for uid, in conn.execute(
        'SELECT recipient_id FROM squad_thanks WHERE message_id=? AND sender_id=?',
        (source.message, source.owner)) if str(uid) in people}
    received = {uid for uid, in conn.execute(
        'SELECT sender_id FROM squad_thanks WHERE message_id=? AND recipient_id=?',
        (source.message, source.owner)) if str(uid) in people}
    return sent, received


def thanks_many(source, recipients):
    """Card-bound fixed appreciation, durable across retries and restarts.

    Caller checks live Discord access. The same transaction rechecks attendance,
    preventing a stale UI from writing after a participant snapshot changes.
    No text, names, score or notification is stored.
    """
    initialize()
    with connect_sqlite(STATS_DB) as conn:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute(
            'SELECT names FROM squad_participant_snapshots WHERE message_id=? AND guild_id=? AND channel_id=?',
            (source.message, source.guild, source.channel)).fetchone()
        people = json.loads(row[0]) if row else {}
        if str(source.owner) not in people:
            raise ValueError('Unavailable participant')
        created = 0
        for recipient in recipients:
            if type(recipient) is not int or recipient == source.owner or str(recipient) not in people:
                raise ValueError('Unavailable recipient')
            created += conn.execute(
                'INSERT OR IGNORE INTO squad_thanks VALUES(?,?,?,?)',
                (source.message, source.owner, recipient, int(time.time()))).rowcount
        sent, received = _thanks_counts(conn, source, people)
        return created, sent, received
