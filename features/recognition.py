"""Current endorsements, independent of drinks, match thanks and the XP ledger.

Callers authenticate members and Discord sources. Stored edges, never incrementing
counters, keep repeated clicks and gateway deliveries idempotent.
"""
import config
from core.sqlite_storage import connect_sqlite, initialize_once
from core.storage_paths import STATS_DB


@initialize_once
def initialize():
    with connect_sqlite(STATS_DB) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS player_likes (
                guild INTEGER NOT NULL, target INTEGER NOT NULL, actor INTEGER NOT NULL,
                CHECK(actor <> target), PRIMARY KEY(guild, target, actor)
            );
            CREATE TABLE IF NOT EXISTS work_likes (
                guild INTEGER NOT NULL, forum INTEGER NOT NULL, thread INTEGER NOT NULL,
                actor INTEGER NOT NULL, target INTEGER NOT NULL,
                CHECK(actor <> target), PRIMARY KEY(guild, thread, actor)
            );
            CREATE INDEX IF NOT EXISTS work_likes_author ON work_likes(guild, target);
        """)


def _check(guild, *ids):
    if guild != config.GUILD_ID or any(type(i) is not int or not 0 < i < 2**63 for i in ids):
        raise ValueError("Invalid recognition scope")


def _change(statement, params):
    initialize()
    with connect_sqlite(STATS_DB) as db:
        return db.execute(statement, params).rowcount == 1


def player_liked(guild_id, actor_id, target_id):
    _check(guild_id, actor_id, target_id)
    initialize()
    with connect_sqlite(STATS_DB) as db:
        return db.execute("SELECT 1 FROM player_likes WHERE guild=? AND target=? AND actor=?",
                          (guild_id, target_id, actor_id)).fetchone() is not None


def set_player_like(guild_id, actor_id, target_id, liked):
    _check(guild_id, actor_id, target_id)
    if actor_id == target_id or type(liked) is not bool:
        raise ValueError("Invalid endorsement")
    statement = ("INSERT INTO player_likes(guild,target,actor) VALUES(?,?,?) ON CONFLICT DO NOTHING"
                 if liked else "DELETE FROM player_likes WHERE guild=? AND target=? AND actor=?")
    return _change(statement, (guild_id, target_id, actor_id))


def add_work_like(guild_id, forum_id, thread_id, actor_id, target_id):
    _check(guild_id, forum_id, thread_id, actor_id, target_id)
    if actor_id == target_id or forum_id not in config.GAME_GUIDE_FORUM_IDS | {config.PLAYTEST_FORUM_ID}:
        raise ValueError("Invalid work endorsement")
    return _change("""INSERT INTO work_likes(guild,forum,thread,actor,target)
                      VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING""",
                   (guild_id, forum_id, thread_id, actor_id, target_id))


def remove_work_like(guild_id, thread_id, actor_id):
    _check(guild_id, thread_id, actor_id)
    return _change("DELETE FROM work_likes WHERE guild=? AND thread=? AND actor=?",
                   (guild_id, thread_id, actor_id))


def clear_work_likes(guild_id, thread_id):
    _check(guild_id, thread_id)
    initialize()
    with connect_sqlite(STATS_DB) as db:
        return db.execute("DELETE FROM work_likes WHERE guild=? AND thread=?",
                          (guild_id, thread_id)).rowcount > 0


def counts(guild_id, target_id):
    """One read snapshot. No liker IDs, forum names or links on cards."""
    _check(guild_id, target_id)
    initialize()
    with connect_sqlite(STATS_DB) as db:
        return db.execute("""SELECT
            (SELECT count(*) FROM player_likes WHERE guild=? AND target=?),
            (SELECT count(*) FROM work_likes WHERE guild=? AND target=?)""",
                          (guild_id, target_id) * 2).fetchone()
