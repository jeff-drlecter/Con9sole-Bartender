"""Private, self-entered game handles and short-lived reciprocal consent.

No public roster, telemetry, API lookup or notification is produced here. Handles
are stored once; consent contains only revisions, never copies of either handle.
"""
from datetime import datetime, timezone
import time
import uuid
import unicodedata

from core.sqlite_storage import connect_sqlite, initialize_once
from core.storage_paths import STATS_DB
from features import game_id_options as options, steam_profiles as steam

PROVIDERS = {'psn': 'PSN Online ID', 'ea': 'EA ID', 'steam': 'Steam 好友代碼', 'riot': 'Riot ID（Name#tag）'}
PROVIDERS.update({key: field.label for key, field in options.FIELDS.items()})
TTL = 15 * 60
EDIT_WINDOW = 300
POST_TTL = 900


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
    if provider in options.FIELDS:
        return options.validate(provider, value)
    if provider == 'steam':
        return steam.friend_code(value)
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
                          'riot': '請填完整 Riot ID「名稱#標籤」，例如 Player#TW；名稱最多 64 字、標籤最多 16 字。'}[provider])
    return value


@initialize_once
def initialize():
    with connect_sqlite(STATS_DB) as db:
        db.execute('''CREATE TABLE IF NOT EXISTS game_id_alternates (
            guild INTEGER NOT NULL, member INTEGER NOT NULL, provider TEXT NOT NULL,
            value TEXT NOT NULL, token TEXT PRIMARY KEY, UNIQUE(guild,member,provider,value))''')
        # Keep the link proof on a revision, never a second copy of a private ID.
        db.execute('CREATE TABLE IF NOT EXISTS game_id_steam_checks (token TEXT PRIMARY KEY)')
        # Short-lived receipts contain no handles or message bodies. Re-fetch only at cutoff.
        db.execute('''CREATE TABLE IF NOT EXISTS game_id_posts (
            post INTEGER PRIMARY KEY, guild INTEGER NOT NULL, channel INTEGER NOT NULL,
            member INTEGER NOT NULL, created REAL NOT NULL, hinted INTEGER NOT NULL,
            done INTEGER NOT NULL DEFAULT 0)''')
        db.execute('''CREATE TABLE IF NOT EXISTS game_id_barriers (
            guild INTEGER NOT NULL, member INTEGER NOT NULL, provider TEXT NOT NULL,
            changed REAL NOT NULL, PRIMARY KEY(guild,member,provider))''')
        db.execute('''CREATE TABLE IF NOT EXISTS member_game_ids (
            guild INTEGER NOT NULL, member INTEGER NOT NULL, provider TEXT NOT NULL,
            value TEXT NOT NULL, revision TEXT NOT NULL,
            PRIMARY KEY(guild,member,provider))''')
        # Explicit card visibility is independent of temporary teammate consent.
        db.execute('''CREATE TABLE IF NOT EXISTS game_id_showcase (
            guild INTEGER NOT NULL, member INTEGER NOT NULL, provider TEXT NOT NULL,
            revision TEXT NOT NULL, joined TEXT NOT NULL, visible INTEGER NOT NULL,
            version TEXT NOT NULL, PRIMARY KEY(guild,member,provider))''')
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


def configured(guild, member):
    """Only the requesting player's setup flags are needed to build the picker."""
    initialize()
    with connect_sqlite(STATS_DB) as db:
        return {row[0] for row in db.execute(
            'SELECT provider FROM member_game_ids WHERE guild=? AND member=?', (guild, member))}


def own(guild, member):
    initialize()
    with connect_sqlite(STATS_DB) as db:
        _cleanup(db, time.time())
        return {p: (_display(p, value), rev) for p, value, rev in db.execute(
            'SELECT provider,value,revision FROM member_game_ids WHERE guild=? AND member=?', (guild, member))}


def membership_key(member):
    joined = getattr(member, 'joined_at', None)
    if isinstance(joined, datetime) and joined.utcoffset() is not None:
        return joined.astimezone(timezone.utc).isoformat()
    return None


def visibility(guild, member, joined):
    """Private manager state only. A hidden row prevents replay of an old publish button."""
    initialize()
    with connect_sqlite(STATS_DB) as db:
        return {provider: (rev, version, bool(visible)) for provider, rev, version, visible in
                db.execute("""SELECT provider,revision,version,visible FROM game_id_showcase
                    WHERE guild=? AND member=? AND joined=?""", (guild, member, joined))}


def set_visibility(guild, member, joined, provider, revision, version, visible):
    if not joined or provider not in PROVIDERS or type(visible) is not bool:
        return False
    initialize()
    key = (guild, member, provider)
    with connect_sqlite(STATS_DB) as db:
        db.execute('BEGIN IMMEDIATE')
        current = _primary(db, *key)
        if not current or current[1] != revision:
            return False
        row = db.execute("""SELECT version,visible FROM game_id_showcase
            WHERE guild=? AND member=? AND provider=? AND revision=? AND joined=?""",
                         (*key, revision, joined)).fetchone()
        if (row[0] if row else None) != version or bool(row and row[1]) == visible:
            return False
        if visible:
            validate(provider, _display(provider, current[0]))
        db.execute('INSERT OR REPLACE INTO game_id_showcase VALUES (?,?,?,?,?,?,?)',
                   (*key, revision, joined, visible, uuid.uuid4().hex))
        return True


def visible_ids(guild, member, joined):
    """Query only expressly published, current primary handles, never the private inventory."""
    if not joined:
        return []
    initialize()
    result = []
    with connect_sqlite(STATS_DB) as db:
        for provider, value, checked in db.execute("""
                SELECT m.provider,m.value,c.token IS NOT NULL FROM member_game_ids m
                JOIN game_id_showcase s USING(guild,member,provider,revision)
                LEFT JOIN game_id_steam_checks c ON c.token=m.revision
                WHERE m.guild=? AND m.member=? AND s.joined=? AND s.visible=1
                ORDER BY m.provider""", (guild, member, joined)):
            try:
                value = validate(provider, _display(provider, value))
            except ValueError:
                continue
            if value:
                link = steam.profile_url(value) if checked and provider == 'steam' else None
                result.append((PROVIDERS[provider], value, link))
    return result


def _accounts(db, guild, member):
    return db.execute("""SELECT value,revision FROM member_game_ids
        WHERE guild=? AND member=? AND provider='steam'
        UNION ALL SELECT value,token FROM game_id_alternates
        WHERE guild=? AND member=? AND provider='steam'""", (guild, member, guild, member)).fetchall()


def _checked(db, token):
    return db.execute('SELECT 1 FROM game_id_steam_checks WHERE token=?', (token,)).fetchone() is not None


def _sync_checks(db, guild, member, before, verified=None):
    # Retain proof across promotions, but erase it when the account is removed.
    codes = {_identity('steam', v) for v, token in before if _checked(db, token)}
    if verified:
        codes.add(_identity('steam', verified))
    db.executemany('DELETE FROM game_id_steam_checks WHERE token=?', [(t,) for _, t in before])
    db.executemany('INSERT INTO game_id_steam_checks VALUES (?)',
                   [(t,) for v, t in _accounts(db, guild, member) if _identity('steam', v) in codes])


def own_steam_link(guild, member, revision):
    initialize()
    with connect_sqlite(STATS_DB) as db:
        current = _primary(db, guild, member, 'steam')
        if current and current[1] == revision and _checked(db, revision):
            return steam.profile_url(_display('steam', current[0]))
    return None


def _steam_version(db, guild, member):
    # The barrier also changes for an explicit delete when no primary exists.
    return db.execute("""SELECT
        (SELECT revision FROM member_game_ids WHERE guild=? AND member=? AND provider='steam'),
        (SELECT changed FROM game_id_barriers WHERE guild=? AND member=? AND provider='steam')""",
                      (guild, member, guild, member)).fetchone()


def steam_version(guild, member):
    initialize()
    with connect_sqlite(STATS_DB) as db:
        return _steam_version(db, guild, member)


def save(guild, member, provider, value, *, checked=False, expected_steam=None, create_only=False):
    value = validate(provider, value)
    initialize()
    with connect_sqlite(STATS_DB) as db:
        db.execute('BEGIN IMMEDIATE')
        _cleanup(db, time.time())
        if create_only and (not value or _primary(db, guild, member, provider)):
            raise ValueError('未變更帳號。請重新查看，或到會員卡編輯已有的 ID。')
        if provider == 'steam':
            if expected_steam is not None and expected_steam != _steam_version(db, guild, member):
                raise ValueError('查詢期間帳號已變更，這次未儲存。請重新開啟會員卡查看。')
            before = _accounts(db, guild, member)
        _replace(db, guild, member, provider, value, time.time())
        if provider == 'steam':
            _sync_checks(db, guild, member, before, value if checked else None)


def _display(provider, value):
    if provider == 'steam':
        try:
            # The original private form allowed up to 20 digits, including padding.
            return steam.friend_code(value.lstrip('0') if len(value) > 10 else value)
        except ValueError:
            pass  # Legacy private entries remain visible to their owner for correction.
    return value


def _identity(provider, value):
    # Retain the submitted spelling, but compare the same identifier used in the URL.
    if provider == 'steam':
        return _display(provider, value).lstrip('0') or '0'
    return value.casefold() if provider == 'psn' else value


def _mark_change(db, guild, member, provider, value, changed):
    # A manual change (including deletion) wins over a delayed public submission.
    if value:
        for token, existing in db.execute('''SELECT token,value FROM game_id_alternates
                WHERE guild=? AND member=? AND provider=?''', (guild, member, provider)).fetchall():
            if _identity(provider, existing) == _identity(provider, value):
                db.execute('DELETE FROM game_id_alternates WHERE token=?', (token,))
    db.execute('DELETE FROM game_id_barriers WHERE changed < ?', (time.time() - POST_TTL,))
    db.execute('INSERT OR REPLACE INTO game_id_barriers VALUES (?,?,?,?)',
               (guild, member, provider, changed))


def _replace(db, guild, member, provider, value, changed):
    _mark_change(db, guild, member, provider, value, changed)
    # Even same-value re-save explicitly resets consent; delete/recreate cannot
    # accidentally recover a grant for an older handle revision.
    db.execute('DELETE FROM game_id_consents WHERE guild=? AND (a=? OR b=?) AND provider=?',
               (guild, member, member, provider))
    db.execute('DELETE FROM game_id_showcase WHERE guild=? AND member=? AND provider=?', (guild, member, provider))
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
        handles = {uid: (_display(provider, v), r) for uid, v, r in db.execute(
            'SELECT member,value,revision FROM member_game_ids WHERE guild=? AND provider=? AND member IN (?,?)',
            (guild, provider, a, b))}
        if len(handles) != 2:
            return {'state': 'missing', 'own_missing': actor not in handles}
        revisions = (handles[a][1], handles[b][1])
        if withdraw and expected is not None and expected != revisions:
            return {'state': 'changed'}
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
            if provider == 'steam' and _checked(db, handles[partner][1]):
                result['partner_link'] = steam.profile_url(result['partner'])
        return result


def queue_post(post, guild, channel, member, created, hinted):
    initialize()
    with connect_sqlite(STATS_DB) as db:
        if not 0 <= time.time() - created < EDIT_WINDOW:
            return False
        return db.execute('INSERT OR IGNORE INTO game_id_posts VALUES (?,?,?,?,?,?,0)',
                          (post, guild, channel, member, created, hinted)).rowcount == 1


def due_posts(guild, channel):
    initialize()
    now = time.time()
    with connect_sqlite(STATS_DB) as db:
        if db.execute('SELECT 1 FROM game_id_posts WHERE created<=? LIMIT 1', (now - POST_TTL,)).fetchone():
            db.execute('DELETE FROM game_id_posts WHERE created<=?', (now - POST_TTL,))
        if db.execute('SELECT 1 FROM game_id_barriers WHERE changed<=? LIMIT 1', (now - POST_TTL,)).fetchone():
            db.execute('DELETE FROM game_id_barriers WHERE changed<=?', (now - POST_TTL,))
        if not channel:
            return []
        return db.execute('''SELECT post,member,created,hinted FROM game_id_posts
            WHERE guild=? AND channel=? AND done=0 AND created<=? ORDER BY post LIMIT 20''',
                          (guild, channel, now - EDIT_WINDOW)).fetchall()


def alternates(guild, member):
    initialize()
    with connect_sqlite(STATS_DB) as db:
        return db.execute('''SELECT token,provider,value FROM game_id_alternates
            WHERE guild=? AND member=? ORDER BY provider,rowid''', (guild, member)).fetchall()


def manage_alternate(guild, member, token, promote, expected):
    initialize()
    with connect_sqlite(STATS_DB) as db:
        db.execute('BEGIN IMMEDIATE')
        alt = db.execute('SELECT provider,value FROM game_id_alternates WHERE guild=? AND member=? AND token=?',
                         (guild, member, token)).fetchone()
        if not alt:
            return False
        provider, value = alt
        current = _primary(db, guild, member, provider)
        if (current[1] if current else None) != expected:
            return False
        if provider == 'steam':
            before = _accounts(db, guild, member)
        if promote:
            _replace(db, guild, member, provider, value, time.time())
            if current:
                _add_alternate(db, guild, member, provider, current[0])
        else:
            _mark_change(db, guild, member, provider, value, time.time())
        if provider == 'steam':
            _sync_checks(db, guild, member, before)
        return True


def _add_alternate(db, guild, member, provider, value):
    db.execute('INSERT INTO game_id_alternates VALUES (?,?,?,?,?)',
               (guild, member, provider, value, uuid.uuid4().hex))


def _primary(db, guild, member, provider):
    return db.execute('SELECT value,revision FROM member_game_ids WHERE guild=? AND member=? AND provider=?',
                      (guild, member, provider)).fetchone()


def waiting(post, guild, channel, member):
    initialize()
    with connect_sqlite(STATS_DB) as db:
        return db.execute('''SELECT 1 FROM game_id_posts WHERE post=? AND guild=? AND channel=?
            AND member=? AND done=2 AND created>?''',
                          (post, guild, channel, member, time.time() - POST_TTL)).fetchone() is not None


def finish_post(post, guild, channel, member, registration, choice=None, *, checked=False):
    # 0 queued, 2 awaiting author decision, 1 final. Never replay a public send.
    initialize()
    if choice not in (None, 'replace', 'add', 'cancel'):
        return None
    with connect_sqlite(STATS_DB) as db:
        db.execute('BEGIN IMMEDIATE')
        now = time.time()
        row = db.execute('''SELECT created FROM game_id_posts WHERE post=? AND guild=?
            AND channel=? AND member=? AND done=? AND created>? AND created<=?''',
                         (post, guild, channel, member, 2 if choice else 0,
                          now - POST_TTL, now - EDIT_WINDOW)).fetchone()
        if not row:
            return None
        if not registration or choice == 'cancel':
            db.execute('UPDATE game_id_posts SET done=1 WHERE post=?', (post,))
            return 'cancel'
        provider, value = registration
        key = (guild, member, provider)
        if not value or validate(provider, value) != value:
            return None
        if db.execute('''SELECT 1 FROM game_id_barriers
                WHERE guild=? AND member=? AND provider=? AND changed>=?''', (*key, row[0])).fetchone():
            db.execute('UPDATE game_id_posts SET done=1 WHERE post=?', (post,))
            return 'stale'
        result = _register(db, key, value, choice, row[0], checked)
        db.execute('UPDATE game_id_posts SET done=? WHERE post=?', (2 if result == 'choose' else 1, post))
        return result


def _register(db, key, value, choice, changed, checked, *, promote_extra=False):
    guild, member, provider = key
    if provider == 'steam':
        before = _accounts(db, guild, member)
    current = _primary(db, *key)
    extras = db.execute('SELECT value FROM game_id_alternates WHERE guild=? AND member=? AND provider=?',
                        key).fetchall()
    # Only a privately confirmed primary change may promote a saved alternate.
    existing = [current[0]] if current else []
    if not promote_extra:
        existing.extend(v for (v,) in extras)
    if any(_identity(provider, saved) == _identity(provider, value) for saved in existing):
        result = 'same'
    elif current and choice is None:
        return 'choose'
    elif choice == 'add':
        if len(extras) >= 5:
            result = 'full'
        else:
            _mark_change(db, *key, value, changed)
            _add_alternate(db, *key, value)
            result = 'added'
    else:
        _cleanup(db, time.time())
        _replace(db, *key, value, changed)
        result = 'saved'
    if provider == 'steam' and result != 'full':
        _sync_checks(db, guild, member, before, value if checked else None)
    return result


def steam_search_post(post, guild, channel, member, *, start=False):
    """State 3 waits for a private Steam submission. No name or URL is stored."""
    initialize()
    with connect_sqlite(STATS_DB) as db:
        now = time.time()
        keys = (post, guild, channel, member, now - POST_TTL, now - EDIT_WINDOW)
        where = 'post=? AND guild=? AND channel=? AND member=? AND created>? AND created<=?'
        if start:
            return db.execute('UPDATE game_id_posts SET done=3 WHERE done=0 AND ' + where, keys).rowcount == 1
        return db.execute('SELECT 1 FROM game_id_posts WHERE done=3 AND ' + where, keys).fetchone() is not None


def confirm_steam(guild, member, code, version, choice, *, receipt=None):
    """Commit only the verified candidate shown privately, once per original post."""
    initialize()
    key = (guild, member, 'steam')
    if not code or choice not in ('save', 'replace', 'add') or validate('steam', code) != code:
        return 'stale'
    with connect_sqlite(STATS_DB) as db:
        db.execute('BEGIN IMMEDIATE')
        now = time.time()
        if _steam_version(db, guild, member) != version or bool(version[0]) != (choice != 'save'):
            return 'stale'
        if receipt is not None:
            post, channel = receipt
            if not db.execute('''UPDATE game_id_posts SET done=1 WHERE post=? AND guild=?
                    AND channel=? AND member=? AND done=3 AND created>? AND created<=?
                    AND created>?''',
                    (post, guild, channel, member, now - POST_TTL, now - EDIT_WINDOW, version[1] or 0)).rowcount:
                return 'stale'
        return _register(db, key, code, choice, now, True, promote_extra=choice in ('save', 'replace'))


def application_primary(guild, member, provider, *, db=None):
    """Preview one primary and recheck its exact revision in the submission transaction."""
    if db is None:
        initialize()
        with connect_sqlite(STATS_DB) as connection:
            return application_primary(guild, member, provider, db=connection)
    row = _primary(db, guild, member, provider)
    return (_display(provider, row[0]), row[1]) if row and row[1] else None
