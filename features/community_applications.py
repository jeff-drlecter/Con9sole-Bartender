"""Private applications. Callers must refresh Discord access and directory membership first."""
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
import re
import time
import unicodedata
import uuid

from core.sqlite_storage import connect_sqlite, initialize_once
from core.storage_paths import STATS_DB
from features import game_ids

TTL = 7 * 86400
_COLUMNS = 'request_id, key, member, joined, status'


@dataclass(frozen=True)
class Grant:
    pic: int
    pic_joined: str
    provider: str
    region: str
    token: str = field(repr=False)


@dataclass(frozen=True)
class Application:
    request_id: str
    key: str
    member: int
    joined: str
    status: str


@dataclass(frozen=True)
class Detail(Application):
    handle: str = field(repr=False)


@initialize_once
def initialize():
    with connect_sqlite(STATS_DB) as db:
        db.execute('BEGIN IMMEDIATE')
        create_schema(db)


def create_schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS community_application_grants (
        guild INTEGER NOT NULL, key TEXT NOT NULL, revision INTEGER NOT NULL,
        pic INTEGER, pic_joined TEXT, provider TEXT, region TEXT, token TEXT,
        PRIMARY KEY (guild,key))''')
    # Only opaque, random confirm-view IDs outlive their private results.
    db.execute('CREATE TABLE IF NOT EXISTS community_application_receipts (request_id TEXT PRIMARY KEY)')
    db.execute('''CREATE TABLE IF NOT EXISTS community_applications (
        request_id TEXT PRIMARY KEY, guild INTEGER NOT NULL, key TEXT NOT NULL,
        member INTEGER NOT NULL, joined TEXT NOT NULL, status TEXT NOT NULL,
        handle TEXT, expires REAL NOT NULL,
        CHECK ((status='pending') = (handle IS NOT NULL)))''')
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS community_application_pending
        ON community_applications(guild,key,member) WHERE status='pending'""")
    # Legacy previews promised no DM. Keep the old table layout for rollback.
    db.execute('''CREATE TABLE IF NOT EXISTS community_result_dm_consent (
        request_id TEXT PRIMARY KEY REFERENCES community_applications(request_id) ON DELETE CASCADE)''')


_DEFAULT = object()


@contextmanager
def _transaction(db=_DEFAULT):
    # Production uses a fresh ClosingConnection. An explicitly supplied
    # SQLite connection commits/rolls back here, but belongs to its caller.
    if db is _DEFAULT:
        initialize()
        db = connect_sqlite(STATS_DB)
    with db:
        db.execute('BEGIN IMMEDIATE')
        now = time.time()
        db.execute("""UPDATE community_applications SET status='expired',handle=NULL,expires=expires+?
            WHERE status='pending' AND expires<=?""", (TTL, now))
        db.execute('DELETE FROM community_applications WHERE expires<=?', (now,))
        db.execute('SAVEPOINT action')
        try:
            yield db, now
        except ValueError:
            # A rejected stale click must not roll back expiry and restore a private ID.
            db.execute('ROLLBACK TO action')
            db.commit()
            raise


def _check(condition):
    if not condition:
        raise ValueError('資料無效或已變更，請重新開啟。')


def _id(value):
    _check(type(value) is int and 0 < value < 2**63)


def _team(guild, key):
    from features.community_directory import stable_key
    _id(guild)
    stable_key(key)


def _identity(member, joined):
    _id(member)
    _check(isinstance(joined, str) and 0 < len(joined) <= 64 and joined.strip())


def _safe(value):
    _check(isinstance(value, str) and value.strip() and len(value.strip()) <= 81)
    text = unicodedata.normalize('NFKC', value)
    _check(not any(unicodedata.category(c).startswith('C') or c in '@<>`[]:\\' for c in text))
    _check(not re.search(r'//|[.。][^\W\d_]{2,}|(?:\d+\.){3}\d+', text))


def validate_handle(provider, value):
    _check(isinstance(provider, str) and provider in game_ids.PROVIDERS)
    _safe(value)
    result = game_ids.validate(provider, value)
    _check(result)
    return result


def _request_id(value):
    _check(isinstance(value, str) and re.fullmatch('[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}', value))


def _revoke(db, guild, key, now):
    db.execute("""UPDATE community_applications SET handle=NULL,
        status=CASE WHEN expires<=? THEN 'expired' ELSE 'revoked' END, expires=min(expires,?)+?
        WHERE guild=? AND key=? AND status='pending'""", (now, now, TTL, guild, key))
    db.execute('''UPDATE community_application_grants SET pic=NULL,pic_joined=NULL,provider=NULL,
        region=NULL,token=NULL WHERE guild=? AND key=?''', (guild, key))


def invalidate(guild, key):
    """Revoke before directory edits, without initializing storage on unrelated edits."""
    _team(guild, key)
    if Path(STATS_DB).exists():
        with connect_sqlite(STATS_DB) as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("""SELECT 1 FROM sqlite_master WHERE type='table'
                            AND name='community_application_grants'""").fetchone():
                _revoke(db, guild, key, time.time())


def _current(db, guild, key, revision, *, refresh=False):
    _team(guild, key)
    _check(type(revision) is int and 0 <= revision < 2**63)
    row = db.execute('''SELECT revision,pic,pic_joined,provider,region,token
        FROM community_application_grants WHERE guild=? AND key=?''', (guild, key)).fetchone()
    if not row:
        return None
    if refresh and revision > row[0]:
        _revoke(db, guild, key, time.time())
        db.execute('UPDATE community_application_grants SET revision=? WHERE guild=? AND key=?',
                   (revision, guild, key))
        return None
    _check(revision == row[0])
    return Grant(*row[1:]) if row[1] is not None else None


def config(guild, key, revision):
    with _transaction() as (db, _):
        return _current(db, guild, key, revision, refresh=True)


def configure(guild, key, revision, pic, pic_joined, provider, region, expected, *, db=_DEFAULT):
    with _transaction(db) as (db, now):
        current = _current(db, guild, key, revision, refresh=True)
        _check(current == expected)
        if pic is None:
            _check(pic_joined is provider is region is None and current is not None)
            _revoke(db, guild, key, now)
            return None
        _identity(pic, pic_joined)
        _check(isinstance(provider, str) and provider in game_ids.PROVIDERS)
        _safe(region)
        _check(len(region) <= 32)
        settings = pic, pic_joined, provider, region.strip()
        if current and Grant(*settings, current.token) == current:
            return current
        _revoke(db, guild, key, now)
        token = uuid.uuid4().hex
        db.execute('INSERT OR REPLACE INTO community_application_grants VALUES (?,?,?,?,?,?,?,?)',
                   (guild, key, revision, *settings, token))
        return Grant(*settings, token)


def _require(db, guild, key, revision, grant):
    _check(isinstance(grant, Grant) and grant == _current(db, guild, key, revision))


def _previous(db, guild, key, member):
    row = db.execute("""SELECT request_id,status FROM community_applications
        WHERE guild=? AND key=? AND member=? ORDER BY rowid DESC LIMIT 1""",
        (guild, key, member)).fetchone()
    if row and row[1] == 'pending':
        raise ValueError('已有待批申請，請查看「我的申請」。')
    return row[0] if row else None


def preview_version(guild, key, revision, grant, member, joined, *, db=_DEFAULT):
    _identity(member, joined)
    with _transaction(db) as (db, now):
        _require(db, guild, key, revision, grant)
        # Only a freshly verified, strictly newer membership can supersede an
        # inaccessible pending request. A delayed old click cannot cancel a new one.
        pending = db.execute("""SELECT request_id,joined FROM community_applications
            WHERE guild=? AND key=? AND member=? AND status='pending'""",
            (guild, key, member)).fetchone()
        if pending and pending[1] != joined:
            old, current = map(datetime.fromisoformat, (pending[1], joined))
            _check(old.utcoffset() is not None and current.utcoffset() is not None and old < current)
            db.execute("""UPDATE community_applications SET status='revoked',handle=NULL,expires=?
                WHERE request_id=? AND status='pending'""", (now + TTL, pending[0]))
        return _previous(db, guild, key, member)


def submit(guild, key, revision, grant, member, joined, handle, request_id, *,
           previous=None, primary_revision=None, result_dm=False, db=_DEFAULT):
    _identity(member, joined)
    _request_id(request_id)
    with _transaction(db) as (db, now):
        _require(db, guild, key, revision, grant)
        _check(member != grant.pic)
        # A concurrent submit followed by withdrawal/decision still changes the
        # last receipt. A previously empty slot is not reusable consent.
        _check(_previous(db, guild, key, member) == previous)
        value = validate_handle(grant.provider, handle)
        if primary_revision is not None:
            _check(game_ids.application_primary(guild, member, grant.provider, db=db)
                   == (value, primary_revision))
        _check(db.execute('INSERT OR IGNORE INTO community_application_receipts VALUES (?)',
                          (request_id,)).rowcount == 1)
        _check(db.execute("""INSERT OR IGNORE INTO community_applications
            VALUES (?,?,?,?,?,'pending',?,?)""",
            (request_id, guild, key, member, joined, value, now + TTL)).rowcount == 1)
        if result_dm is True:
            db.execute('INSERT INTO community_result_dm_consent (request_id) VALUES (?)', (request_id,))


def mine(guild, member, joined, *, db=_DEFAULT):
    _id(guild)
    _identity(member, joined)
    with _transaction(db) as (db, _):
        return [Application(*row) for row in db.execute(f'''SELECT {_COLUMNS} FROM community_applications
            WHERE guild=? AND member=? AND joined=? ORDER BY rowid DESC''', (guild, member, joined))]


def queue(guild, key, revision, grant, *, db=_DEFAULT):
    with _transaction(db) as (db, _):
        _require(db, guild, key, revision, grant)
        return [Application(*row) for row in db.execute(f"""SELECT {_COLUMNS} FROM community_applications
            WHERE guild=? AND key=? AND status='pending' ORDER BY rowid""", (guild, key))]


def detail(guild, key, revision, grant, request_id, *, db=_DEFAULT):
    _request_id(request_id)
    with _transaction(db) as (db, _):
        _require(db, guild, key, revision, grant)
        row = db.execute(f"""SELECT {_COLUMNS},handle FROM community_applications
            WHERE guild=? AND key=? AND request_id=? AND status='pending'""", (guild, key, request_id)).fetchone()
        _check(row)
        return Detail(*row)


def decide(guild, key, revision, grant, request_id, approve, *, applicant=None, db=_DEFAULT):
    """Only the winning commit can authorize a single, non-replayable DM attempt."""
    _request_id(request_id)
    _check(type(approve) is bool)
    with _transaction(db) as (db, now):
        _require(db, guild, key, revision, grant)
        if applicant is not None:
            _check(db.execute("""SELECT member,joined FROM community_applications
                WHERE request_id=? AND guild=? AND key=? AND status='pending'""",
                (request_id, guild, key)).fetchone() == applicant)
        _check(db.execute("""UPDATE community_applications SET status=?,handle=NULL,expires=?
            WHERE guild=? AND key=? AND request_id=? AND status='pending'""",
            ('approved' if approve else 'rejected', now + TTL, guild, key, request_id)).rowcount == 1)
        consent = db.execute('DELETE FROM community_result_dm_consent WHERE request_id=?',
                             (request_id,)).rowcount == 1
    return applicant is not None and consent


def withdraw(guild, member, joined, request_id, *, db=_DEFAULT):
    _request_id(request_id)
    _id(guild)
    _identity(member, joined)
    with _transaction(db) as (db, now):
        _check(db.execute("""UPDATE community_applications SET status='withdrawn',handle=NULL,expires=?
            WHERE guild=? AND member=? AND joined=? AND request_id=? AND status='pending'""",
            (now + TTL, guild, member, joined, request_id)).rowcount == 1)
