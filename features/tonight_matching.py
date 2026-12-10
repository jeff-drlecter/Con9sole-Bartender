"""Expiring opt-in game matching in the existing stats database; no delivery queue."""
import time
import unicodedata

import config
from core.sqlite_storage import connect_sqlite, initialize_once
from core.storage_paths import STATS_DB
from features.squad_plans import tonight_end

PAGE_SIZE = 20
MAX_PAGE = 49


def game_key(value):
    label = ' '.join(unicodedata.normalize('NFKC', value).split())
    if not label or len(label) > 80 or any(c in label for c in '@<>'):
        raise ValueError('請輸入 1–80 字的遊戲名稱，不含提及。')
    if any(unicodedata.category(c).startswith('C') for c in label):
        raise ValueError('遊戲名稱含有無法辨識的字元。')
    return label, label.casefold()


@initialize_once
def initialize():
    with connect_sqlite(STATS_DB) as conn:
        conn.execute('''CREATE TABLE IF NOT EXISTS tonight_matching (
            guild INTEGER NOT NULL, channel INTEGER NOT NULL, user INTEGER NOT NULL,
            game TEXT NOT NULL, label TEXT NOT NULL, enabled INTEGER NOT NULL,
            revision INTEGER NOT NULL, until INTEGER NOT NULL,
            PRIMARY KEY(guild, channel, user))''')
        conn.execute('CREATE INDEX IF NOT EXISTS tonight_matching_expiry ON tonight_matching(until)')
        conn.execute('''CREATE INDEX IF NOT EXISTS tonight_matching_lookup
            ON tonight_matching(guild, channel, game, enabled, until, user)''')



def prune():
    """Existing daily squad maintenance also removes idle expired registrations."""
    if not STATS_DB.exists():
        return 0
    with connect_sqlite(STATS_DB) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tonight_matching'").fetchone():
            return 0
        return conn.execute('DELETE FROM tonight_matching WHERE until<=?', (time.time(),)).rowcount


def snapshot(source, until, *, change=None, page=0):
    """CAS consent; callers authorize Discord access before using this local store.

    change=(revision, game label) opts in; change=(revision, None) withdraws.
    No identities are returned until the caller has opted into that same game.
    """
    if (source.guild != config.GUILD_ID or type(source.owner) is not int or source.owner <= 0
            or type(source.channel) is not int or source.channel <= 0
            or until != tonight_end(time.time())):
        raise ValueError('Expired or foreign matching panel')
    if type(page) is not int or not 0 <= page <= MAX_PAGE:
        raise ValueError('Invalid page')
    wanted = game_key(change[1]) if change is not None and change[1] is not None else None
    initialize()
    with connect_sqlite(STATS_DB) as conn:
        conn.execute('BEGIN IMMEDIATE')
        now = time.time()
        if until != tonight_end(now):
            raise ValueError('Expired matching panel')
        conn.execute('DELETE FROM tonight_matching WHERE until<=?', (now,))
        key = source.guild, source.channel, source.owner
        row = conn.execute('''SELECT game,label,enabled,revision FROM tonight_matching
            WHERE guild=? AND channel=? AND user=?''', key).fetchone()
        game, label, enabled, revision = row or ('', '', False, 0)
        conflict = change is not None and change[0] != revision
        if change is not None and not conflict:
            new_label, new_game = wanted or ('', '')
            new_enabled = wanted is not None
            if (new_game, new_label, new_enabled) != (game, label, bool(enabled)):
                game, label, enabled, revision = new_game, new_label, new_enabled, revision + 1
                conn.execute('''INSERT INTO tonight_matching VALUES(?,?,?,?,?,?,?,?)
                    ON CONFLICT(guild,channel,user) DO UPDATE SET game=excluded.game,
                    label=excluded.label, enabled=excluded.enabled,
                    revision=excluded.revision, until=excluded.until''',
                    (*key, game, label, int(enabled), revision, until))
        peers = []
        if enabled:
            peers = [uid for uid, in conn.execute('''SELECT user FROM tonight_matching
                WHERE guild=? AND channel=? AND game=? AND enabled=1 AND until=? AND user<>?
                ORDER BY user LIMIT ? OFFSET ?''',
                (source.guild, source.channel, game, until, source.owner, PAGE_SIZE+1, page*PAGE_SIZE))]
        return dict(game=game, label=label, enabled=bool(enabled), revision=revision,
                    peers=peers[:PAGE_SIZE], more=len(peers)>PAGE_SIZE and page<MAX_PAGE,
                    conflict=conflict)
