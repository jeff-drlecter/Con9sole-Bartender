"""Persist a single retry only for positive non-delivery evidence."""
from datetime import datetime, timedelta

from core.sqlite_storage import connect_sqlite

# Recovery is for a current reminder only. Never sweep old uncertain rows.
GRACE = timedelta(minutes=5)
MATCH = 'guild=? AND member=? AND joined=? AND message=?'


def defer(path, row, channel, retry, due, now, delay, limited):
    expected = 'retry_reserved' if retry else 'reserved'
    ready = now + timedelta(seconds=delay)
    eligible = not retry and due <= now and ready < due + GRACE
    with connect_sqlite(path) as db:
        db.execute('BEGIN IMMEDIATE')
        if not db.execute(f'UPDATE welcome_reminder SET state=? WHERE {MATCH} AND state=?',
                          ('retry_wait' if eligible else 'needs_review', *row, expected)).rowcount:
            return
        db.execute("""CREATE TABLE IF NOT EXISTS welcome_retry(
            guild INTEGER, member INTEGER, joined TEXT, message INTEGER,
            channel INTEGER, ready REAL, pause REAL,
            PRIMARY KEY(guild,member,joined,message))""")
        db.execute('CREATE INDEX IF NOT EXISTS welcome_pause ON welcome_retry(guild,pause)')
        db.execute("""CREATE INDEX IF NOT EXISTS welcome_retry_wait
                      ON welcome_reminder(guild, joined) WHERE state='retry_wait'""")
        pause = ready.timestamp() if limited else 0
        if retry:
            db.execute(f'UPDATE welcome_retry SET pause=max(pause,?) WHERE {MATCH}', (pause, *row))
        else:
            db.execute('INSERT INTO welcome_retry VALUES (?,?,?,?,?,?,?)',
                       (*row, channel, ready.timestamp(), pause))


def next_due(db, guild, channel, first, delay):
    """Pick by due time so a refused connection doesn't stall other reminders."""
    choices = []
    if first:
        choices.append((datetime.fromisoformat(first[2]) + delay, first, False))
    pause = 0
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='welcome_retry'").fetchone():
        pause = db.execute('SELECT max(pause) FROM welcome_retry WHERE guild=?', (guild,)).fetchone()[0] or 0
        row = db.execute("""SELECT guild,member,joined,message,ready
            FROM welcome_reminder JOIN welcome_retry USING(guild,member,joined,message)
            WHERE guild=? AND channel=? AND state='retry_wait' ORDER BY ready LIMIT 1""",
                         (guild, channel)).fetchone()
        if row:
            choices.append((datetime.fromtimestamp(row[4], datetime.fromisoformat(row[2]).tzinfo),
                            row[:4], True))
    if choices:
        due, values, retry = min(choices)
        return values, max(due.timestamp(), pause), retry
