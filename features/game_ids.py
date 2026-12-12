"""Private, self-entered game handles and short-lived reciprocal consent.

No public roster, telemetry, API lookup or notification is produced here. Handles
are stored once; consent contains only revisions, never copies of either handle.
"""
import re
import time
import uuid
import unicodedata

from core.sqlite_storage import connect_sqlite, initialize_once
from core.storage_paths import STATS_DB

PROVIDERS = {'psn': 'PSN Online ID', 'ea': 'EA ID', 'steam': 'Steam Friend Code', 'riot': 'Riot ID（Name#tag）'}
TTL = 15 * 60


def validate(provider, value):
    value = str(value).strip()
    if provider not in PROVIDERS:
        raise ValueError('請選擇支援的平台。')
    if not value:
        return ''
    # These are safety/structure limits, not platform eligibility rules. In
    # particular existing Riot region tags (#TW/#JP) remain usable.
    unsafe = any(unicodedata.category(c).startswith('C') or c in '@<>`' for c in value)
    valid = not unsafe and len(value) <= 81
    if provider == 'steam':
        valid = valid and bool(re.fullmatch(r'[0-9]{1,20}', value))
    elif provider == 'riot':
        parts = value.split('#')
        valid = valid and len(parts) == 2 and 1 <= len(parts[0]) <= 64 and 1 <= len(parts[1]) <= 16
        valid = valid and all(part.strip() == part and part for part in parts)
        valid = valid and not any(c.isspace() for c in parts[-1])
    else:
        valid = valid and len(value) <= 64 and not any(c.isspace() or c == '#' for c in value)
    if not valid:
        raise ValueError({'psn': '請填 PSN Online ID，不含空白或標記（最多 64 字）。',
                          'ea': '請填 EA ID，不含空白或標記（最多 64 字）。',
                          'steam': 'Steam Friend Code 請填數字，不是 Steam 帳號或個人檔案網址。',
                          'riot': '請填完整 Riot ID「名稱#標籤」，例如 Player#TW；名稱最多 64 字、標籤最多 16 字。'}[provider])
    return value


@initialize_once
def initialize():
    with connect_sqlite(STATS_DB) as db:
        db.execute('''CREATE TABLE IF NOT EXISTS member_game_ids (
            guild INTEGER NOT NULL, member INTEGER NOT NULL, provider TEXT NOT NULL,
            value TEXT NOT NULL, revision TEXT NOT NULL,
            PRIMARY KEY(guild,member,provider))''')
        db.execute('''CREATE TABLE IF NOT EXISTS game_id_consents (
            guild INTEGER NOT NULL, scope TEXT NOT NULL, a INTEGER NOT NULL,
            b INTEGER NOT NULL, provider TEXT NOT NULL, ar TEXT NOT NULL, br TEXT NOT NULL,
            ac INTEGER NOT NULL DEFAULT 0, bc INTEGER NOT NULL DEFAULT 0, expires REAL NOT NULL,
            PRIMARY KEY(guild,scope,a,b,provider))''')
        db.execute('''CREATE TABLE IF NOT EXISTS game_id_invite_limits (
            guild INTEGER NOT NULL, sender INTEGER NOT NULL, recipient INTEGER NOT NULL,
            expires REAL NOT NULL, PRIMARY KEY(guild,sender,recipient))''')


def has_provider(guild, member, provider):
    initialize()
    with connect_sqlite(STATS_DB) as db:
        return db.execute('SELECT 1 FROM member_game_ids WHERE guild=? AND member=? AND provider=?',
                          (guild, member, provider)).fetchone() is not None


def reserve_invite(guild, sender, recipient):
    # Reserve before Discord I/O, even on an ambiguous send. No game handles or message bodies stored here.
    initialize()
    with connect_sqlite(STATS_DB) as db:
        db.execute('BEGIN IMMEDIATE')
        now = time.time()
        _cleanup(db, now)
        if sender == recipient or db.execute('''SELECT COUNT(*) FROM game_id_invite_limits
                WHERE guild=? AND sender=?''', (guild, sender)).fetchone()[0] >= 5:
            return False
        if db.execute('''SELECT COUNT(*) FROM game_id_invite_limits
                WHERE guild=? AND recipient=?''', (guild, recipient)).fetchone()[0] >= 3:
            return False
        return db.execute('INSERT OR IGNORE INTO game_id_invite_limits VALUES (?,?,?,?)',
                          (guild, sender, recipient, now + TTL)).rowcount == 1


def _cleanup(db, now):
    db.execute('DELETE FROM game_id_invite_limits WHERE expires<=?', (now,))
    db.execute('DELETE FROM game_id_consents WHERE expires<=?', (now,))


def own(guild, member):
    initialize()
    with connect_sqlite(STATS_DB) as db:
        _cleanup(db, time.time())
        return {p: (value, rev) for p, value, rev in db.execute(
            'SELECT provider,value,revision FROM member_game_ids WHERE guild=? AND member=?', (guild, member))}


def save(guild, member, provider, value):
    value = validate(provider, value)
    initialize()
    with connect_sqlite(STATS_DB) as db:
        db.execute('BEGIN IMMEDIATE')
        _cleanup(db, time.time())
        # Even same-value re-save explicitly resets consent; delete/recreate cannot
        # accidentally recover a grant for an older handle revision.
        db.execute('DELETE FROM game_id_consents WHERE guild=? AND (a=? OR b=?) AND provider=?',
                   (guild, member, member, provider))
        db.execute('DELETE FROM member_game_ids WHERE guild=? AND member=? AND provider=?', (guild, member, provider))
        if value:
            db.execute('INSERT INTO member_game_ids VALUES (?,?,?,?,?)', (guild, member, provider, value, uuid.uuid4().hex))


def revoke(guild, member):
    initialize()
    with connect_sqlite(STATS_DB) as db:
        _cleanup(db, time.time())
        db.execute('DELETE FROM game_id_consents WHERE guild=? AND (a=? OR b=?)', (guild, member, member))


def exchange(guild, scope, actor, partner, provider, *, consent=False, expected=None, withdraw=False, now=None, invited_until=None):
    """One transaction validates handle revisions and returns a private snapshot.

    UI supplies expected revisions captured by the confirmation preview. Only the
    current actor's flag changes. Unilateral reads never expose the other value.
    """
    if actor == partner or provider not in PROVIDERS or not scope:
        raise ValueError('無效的互加好友選擇。')
    initialize()
    now = time.time() if now is None else now
    a, b = sorted((actor, partner))
    key = (guild, scope, a, b, provider)
    with connect_sqlite(STATS_DB) as db:
        db.execute('BEGIN IMMEDIATE')
        _cleanup(db, now)
        handles = {uid: (v, r) for uid, v, r in db.execute(
            'SELECT member,value,revision FROM member_game_ids WHERE guild=? AND provider=? AND member IN (?,?)',
            (guild, provider, a, b))}
        if len(handles) != 2:
            return {'state': 'missing', 'own_missing': actor not in handles}
        revisions = (handles[a][1], handles[b][1])
        row = db.execute('SELECT ar,br,ac,bc,expires FROM game_id_consents WHERE guild=? AND scope=? AND a=? AND b=? AND provider=?', key).fetchone()
        if row and (row[:2] != revisions or withdraw):
            db.execute('DELETE FROM game_id_consents WHERE guild=? AND scope=? AND a=? AND b=? AND provider=?', key)
            row = None
        if invited_until is not None:
            # An old button cannot grant consent after withdrawal or a new request.
            if not row or row[4] != invited_until or not row[3 if actor == a else 2]:
                return {'state': 'changed'}
        if consent:
            if expected != revisions:
                return {'state': 'changed'}
            if row is None:
                db.execute('INSERT INTO game_id_consents VALUES (?,?,?,?,?,?,?,0,0,?)', (*key, *revisions, now + TTL))
            column = 'ac' if actor == a else 'bc'
            db.execute(f'UPDATE game_id_consents SET {column}=1 WHERE guild=? AND scope=? AND a=? AND b=? AND provider=?', key)
            row = db.execute('SELECT ar,br,ac,bc,expires FROM game_id_consents WHERE guild=? AND scope=? AND a=? AND b=? AND provider=?', key).fetchone()
        mine = bool(row and row[2 if actor == a else 3])
        both = bool(row and row[2] and row[3])
        result = {'state': 'shared' if both else ('waiting' if mine else 'ready'),
                  'revisions': revisions, 'own': handles[actor][0]}
        if mine:
            result['expires'] = row[4]
        if both:
            result['partner'] = handles[partner][0]
        return result
