"""Viewer consent and one durable dispatch claim per Twitch broadcast."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re
import time

from core.sqlite_storage import connect_sqlite


def identity(stream):
    tid = (stream or {}).get('user_id')
    return tid if isinstance(tid, str) and re.fullmatch(r'[1-9][0-9]{0,24}', tid) else None


@dataclass(frozen=True)
class Dispatch:
    guild: int
    login: str
    twitch: str
    stream: str
    channel: int
    message: int
    viewers: tuple


class Subscriptions:
    def __init__(self, path):
        self.path = path
        with connect_sqlite(path) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS stream_follows (
                guild INTEGER, twitch TEXT, viewer INTEGER, login TEXT, since REAL NOT NULL,
                PRIMARY KEY(guild,twitch,viewer))''')
            db.execute('''CREATE TABLE IF NOT EXISTS stream_broadcasts (
                guild INTEGER, twitch TEXT, stream TEXT, login TEXT, channel INTEGER, message INTEGER, notify INTEGER,
                PRIMARY KEY(guild,twitch,stream), UNIQUE(guild,channel,message))''')

    def follow(self, guild, twitch, viewer, login, *, joined_at=0):
        with connect_sqlite(self.path) as db:
            # A leave while the bot was offline must not reactivate the old consent.
            db.execute('DELETE FROM stream_follows WHERE guild=? AND viewer=? AND since<?',
                       (guild, viewer, joined_at))
            return db.execute('INSERT OR IGNORE INTO stream_follows VALUES(?,?,?,?,?)',
                              (guild, twitch, viewer, login, time.time())).rowcount == 1

    def remove(self, guild, viewer, twitch=None):
        with connect_sqlite(self.path) as db:
            if twitch is None:
                return db.execute('DELETE FROM stream_follows WHERE guild=? AND viewer=?', (guild, viewer)).rowcount
            return db.execute('DELETE FROM stream_follows WHERE guild=? AND viewer=? AND twitch=?',
                              (guild, viewer, twitch)).rowcount

    def mine(self, guild, viewer, *, joined_at=0):
        with connect_sqlite(self.path) as db:
            if joined_at:
                db.execute('DELETE FROM stream_follows WHERE guild=? AND viewer=? AND since<?',
                           (guild, viewer, joined_at))
            return db.execute('SELECT twitch,login FROM stream_follows WHERE guild=? AND viewer=? ORDER BY login,twitch',
                              (guild, viewer)).fetchall()

    def claim(self, batch):
        # A duplicate worker, double invocation, or uncertain partial delivery cannot retry.
        with connect_sqlite(self.path) as db:
            return db.execute("""UPDATE stream_broadcasts SET notify=0
                WHERE guild=? AND twitch=? AND stream=? AND channel=? AND message=? AND notify=1""",
                (batch.guild, batch.twitch, batch.stream, batch.channel, batch.message)).rowcount == 1

    def current(self, batch, viewer, since):
        with connect_sqlite(self.path) as db:
            return db.execute('SELECT 1 FROM stream_follows WHERE guild=? AND twitch=? AND viewer=? AND since=?',
                              (batch.guild, batch.twitch, viewer, since)).fetchone() is not None

    def card(self, guild, channel, message):
        with connect_sqlite(self.path) as db:
            return db.execute('SELECT twitch,login,stream FROM stream_broadcasts WHERE guild=? AND channel=? AND message=?',
                              (guild, channel, message)).fetchone()

    def previous(self, guild, stream):
        with connect_sqlite(self.path) as db:
            return db.execute('SELECT channel,message,login FROM stream_broadcasts WHERE guild=? AND twitch=? AND stream=?',
                              (guild, identity(stream), stream['id'])).fetchone()

    def record(self, guild, login, stream, channel=None, message=None, *, notify=False):
        """Claim the entire batch before any DM. Never replay a partial or unknown send."""
        twitch = identity(stream)
        if not twitch or stream.get('user_login', '').lower() != login:
            return None
        with connect_sqlite(self.path) as db:
            first = db.execute('INSERT OR IGNORE INTO stream_broadcasts VALUES(?,?,?,?,?,?,?)',
                               (guild, twitch, stream['id'], login, channel, message, notify)).rowcount
            if not first or not notify or not message or not channel:
                return None
            start = datetime.fromisoformat(stream['started_at'].replace('Z', '+00:00'))
            if start.tzinfo is None:
                return None
            viewers = tuple(db.execute('SELECT viewer,since FROM stream_follows WHERE guild=? AND twitch=? AND since<?',
                                       (guild, twitch, min(time.time(), start.timestamp()))))
            if viewers:
                return Dispatch(guild, login, twitch, stream['id'], channel, message, viewers)
