"""One voluntary squad per channel and member. No game IDs or contact details."""
import re
import secrets
import time
from dataclasses import dataclass

import config
from core.sqlite_storage import connect_sqlite, initialize_once
from core.storage_paths import STATS_DB

DURATION = 90 * 86400
CAP = 12


class SquadError(ValueError):
    """Only messages written here are suitable for display."""


@dataclass(frozen=True)
class Seat:
    revision: str = ''
    code: str = ''
    expiry: int = 0
    peers: tuple = ()


@initialize_once
def initialize():
    with connect_sqlite(STATS_DB) as db:
        db.execute('''CREATE TABLE IF NOT EXISTS club_seats (
            guild INTEGER NOT NULL, channel INTEGER NOT NULL, user INTEGER NOT NULL,
            revision TEXT NOT NULL, code TEXT NOT NULL, expiry INTEGER NOT NULL,
            PRIMARY KEY(guild,channel,user))''')
        db.execute('CREATE INDEX IF NOT EXISTS club_seats_team ON club_seats(guild,channel,code)')
        db.execute('CREATE INDEX IF NOT EXISTS club_seats_expiry ON club_seats(expiry)')


def prune():
    if STATS_DB.exists():
        with connect_sqlite(STATS_DB) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='club_seats'").fetchone():
                db.execute('DELETE FROM club_seats WHERE expiry<=?', (time.time(),))


def seat(source, *, expected=None, action='read', code=''):
    if source.guild != config.GUILD_ID or not source.channel or not source.owner:
        raise SquadError('請在社群頻道使用。')
    initialize()
    scope = source.guild, source.channel
    who = (*scope, source.owner)
    with connect_sqlite(STATS_DB) as db:
        db.execute('BEGIN IMMEDIATE')
        now = int(time.time())
        db.execute('DELETE FROM club_seats WHERE expiry<=?', (now,))
        row = db.execute('SELECT revision,code,expiry FROM club_seats WHERE guild=? AND channel=? AND user=?',
                         who).fetchone()
        current = Seat(*row) if row else Seat()
        if action != 'read':
            if expected != current.revision or bool(current.code) != (action == 'leave'):
                raise SquadError('小隊已變更，請重新開啟。')
            if action == 'leave':
                # Retain only a short revision guard against old modal submissions.
                code, expiry = '', now + 1800
            elif action == 'create':
                code, expiry = secrets.token_hex(8), now + DURATION
            elif action == 'join' and re.fullmatch('[0-9a-f]{16}', code):
                size, expiry = db.execute('SELECT COUNT(*),MIN(expiry) FROM club_seats '
                    'WHERE guild=? AND channel=? AND code=?', (*scope, code)).fetchone()
                if not 0 < size < CAP:
                    raise SquadError('小隊碼無效、已到期或已滿。請在同一頻道加入。')
            else:
                raise SquadError('請核對小隊碼。')
            current = Seat(secrets.token_hex(12), code, expiry)
            db.execute('INSERT OR REPLACE INTO club_seats VALUES (?,?,?,?,?,?)',
                       (*who, current.revision, code, expiry))
        if not current.code:
            return current
        peers = db.execute('SELECT user FROM club_seats WHERE guild=? AND channel=? AND code=? '
                           'AND user<>? ORDER BY user LIMIT ?', (*scope, current.code, source.owner, CAP)).fetchall()
        return Seat(current.revision, current.code, current.expiry, tuple(r[0] for r in peers))
