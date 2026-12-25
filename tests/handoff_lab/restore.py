"""Lab-only startup recovery on surviving storage, after exclusive ownership.
No fault names, expected outcomes, supervisor counters or generated retries as inputs.
"""
import asyncio
from contextlib import closing
import sqlite3


def existing(path):
    return sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)


def record_segment(path, guild, member, voice, channel, session, segment, stamp):
    """Persist an already qualified pair before acknowledging it or touching XP."""
    with closing(existing(path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS pending_segment (
            guild INTEGER, member INTEGER, voice TEXT, channel INTEGER,
            session TEXT, segment INTEGER, stamp INTEGER, PRIMARY KEY(guild,voice))""")
        db.execute('BEGIN IMMEDIATE')
        entry = guild, member, voice, channel, session, segment, stamp
        db.execute('INSERT OR IGNORE INTO pending_segment VALUES(?,?,?,?,?,?,?)', entry)
        if db.execute('SELECT * FROM pending_segment WHERE guild=? AND voice=?',
                      (guild, voice)).fetchone() != entry:
            raise RuntimeError('conflicting segment identity')


def drain_segments(ledger, guild, checkpoint=lambda _: None):
    """One owner drains before new work, using original keys, timestamp and Ledger rules."""
    with closing(existing(ledger.path)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_segment'").fetchone():
            return
        rows = db.execute('SELECT * FROM pending_segment WHERE guild=? ORDER BY stamp,rowid',
                          (guild,)).fetchall()
        for _, member, voice, channel, session, segment, stamp in rows:
            share = f'vs:{channel}:{member}:{session}:{segment}'
            for key in (voice, share):
                def receipt():
                    return db.execute('SELECT user,source,stamp FROM xp_events WHERE guild=? AND event=?',
                                      (guild, key)).fetchone()

                if receipt() is None:
                    if key == voice:
                        ledger.award(guild, member, 'voice', key, stamp)
                        checkpoint('voice-commit')
                    else:
                        ledger.share_bonus(guild, member, channel, session, segment, stamp)
                        checkpoint('share-commit')
                if receipt() != (member, 'voice', stamp):
                    # Preserve the intent for review. Never replace a missing receipt
                    # by a direct balance edit or bypass an eligibility/cooldown rule.
                    raise RuntimeError('missing or incompatible XP receipt')
            with db:
                db.execute('DELETE FROM pending_segment WHERE guild=? AND voice=?', (guild, voice))


def stage_notice(path, row):
    """Called after preparing a card and before the real reservation CAS."""
    with closing(existing(path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS lab_dispatch (
            guild INTEGER, member INTEGER, joined TEXT, message INTEGER, phase TEXT,
            PRIMARY KEY (guild,member,joined,message))""")
        db.execute("""INSERT OR IGNORE INTO lab_dispatch
                      SELECT guild,member,joined,message,'prepared' FROM welcome_reminder
                      WHERE (guild,member,joined,message)=(?,?,?,?) AND state='checking'""", row)


def dispatch(path, row, transport):
    """Separate, surviving sender. Commit before invoking the non-idempotent sink.
    A sender failure after this point is ambiguous and must never cause a retry.
    """
    with closing(existing(path)) as db, db:
        claimed = db.execute("""UPDATE lab_dispatch SET phase='started'
            WHERE (guild,member,joined,message)=(?,?,?,?) AND phase='prepared'
            AND EXISTS (SELECT 1 FROM welcome_reminder
                WHERE (guild,member,joined,message)=(?,?,?,?) AND state='reserved')""",
                             (*row, *row)).rowcount
        if claimed != 1:
            raise RuntimeError('unproven or repeated dispatch')
    return transport()


def restore_notices(path, guild):
    """After the old owner exits and its sender drains, only re-arm known unsent work."""
    with closing(existing(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='welcome_reminder'").fetchone():
            return
        db.execute("""UPDATE welcome_reminder SET state='waiting'
                      WHERE guild=? AND state='checking'""", (guild,))
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lab_dispatch'").fetchone():
            db.execute("""UPDATE welcome_reminder SET state='waiting'
                WHERE guild=? AND state='reserved' AND (guild,member,joined,message) IN
                (SELECT guild,member,joined,message FROM lab_dispatch WHERE phase='prepared')""",
                       (guild,))
        db.execute("""UPDATE welcome_reminder SET state='needs_review'
                      WHERE guild=? AND state='reserved'""", (guild,))


async def startup(ledger, path, queue, guild, checkpoint=lambda _: None):
    """Runs once, before admitting new events. Only the normal queue can deliver."""
    await asyncio.to_thread(drain_segments, ledger, guild, checkpoint)
    await asyncio.to_thread(restore_notices, path, guild)
    while await queue.process_next() == 0:
        pass
