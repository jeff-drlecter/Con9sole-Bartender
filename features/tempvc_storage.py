from __future__ import annotations

import time

from core.sqlite_storage import connect_sqlite
from core.storage_paths import STATS_DB


def init_tempvc_db() -> None:
    with connect_sqlite(STATS_DB) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS temp_voice_channels (
            channel_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL,
            creator_id INTEGER, created_at REAL NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS temp_voice_community_names (
            channel_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL,
            owner_id INTEGER NOT NULL, original_name TEXT NOT NULL,
            community_name TEXT, source TEXT NOT NULL
        )""")


def remember(channel_id: int, guild_id: int, creator_id: int | None, *, chat_id: int | None = None) -> None:
    with connect_sqlite(STATS_DB) as conn:
        if chat_id is not None:
            # Only created on first central use. Bind in the ownership transaction,
            # so changing a room's overwrites cannot reassign it to another game.
            conn.execute("""CREATE TABLE IF NOT EXISTS temp_voice_games (
                channel_id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL
            )""")
            conn.execute("INSERT INTO temp_voice_games VALUES (?, ?)", (channel_id, chat_id))
        conn.execute(
            """INSERT INTO temp_voice_channels VALUES (?, ?, ?, ?)
            ON CONFLICT(channel_id) DO UPDATE SET guild_id=excluded.guild_id,
            creator_id=COALESCE(excluded.creator_id, temp_voice_channels.creator_id)""",
            (channel_id, guild_id, creator_id, time.time()),
        )


def _has_bindings(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='temp_voice_games'").fetchone()


def game_bindings(guild_id: int) -> dict[int, int]:
    with connect_sqlite(STATS_DB) as conn:
        if not _has_bindings(conn):
            return {}
        return dict(conn.execute("""SELECT g.channel_id, g.chat_id FROM temp_voice_games g
                                    JOIN temp_voice_channels v USING(channel_id) WHERE v.guild_id=?""",
                                 (guild_id,)))


def forget(channel_id: int) -> None:
    with connect_sqlite(STATS_DB) as conn:
        conn.execute(
            "DELETE FROM temp_voice_channels WHERE channel_id = ?", (channel_id,)
        )
        conn.execute("DELETE FROM temp_voice_community_names WHERE channel_id = ?", (channel_id,))
        if _has_bindings(conn):
            conn.execute("DELETE FROM temp_voice_games WHERE channel_id = ?", (channel_id,))


def community_names(guild_id: int) -> dict[int, dict]:
    with connect_sqlite(STATS_DB) as conn:
        rows = conn.execute("""SELECT n.channel_id, n.owner_id, n.original_name, n.community_name, n.source
            FROM temp_voice_community_names n JOIN temp_voice_channels v USING(channel_id)
            WHERE n.guild_id = ? AND v.guild_id = n.guild_id AND v.creator_id = n.owner_id""",
            (guild_id,)).fetchall()
    return {row[0]: dict(owner_id=row[1], original_name=row[2], community_name=row[3], source=row[4]) for row in rows}


def set_community_name(channel_id: int, guild_id: int, owner_id: int,
                       original_name: str, name: str | None, source: str) -> dict | None:
    """Persist an owned room's latest intent, preserving its pre-community name."""
    with connect_sqlite(STATS_DB) as conn:
        conn.execute('BEGIN IMMEDIATE')
        owner = conn.execute('SELECT creator_id FROM temp_voice_channels WHERE channel_id = ? AND guild_id = ?',
                             (channel_id, guild_id)).fetchone()
        if not owner or owner[0] != owner_id:
            return None
        previous = conn.execute('SELECT owner_id, original_name, source FROM temp_voice_community_names WHERE channel_id = ?',
                                (channel_id,)).fetchone()
        if name is None and previous and previous[2] != source:
            return None
        if previous and previous[0] == owner_id:
            original_name = previous[1]
        elif name is None:
            return dict(owner_id=owner_id, original_name=original_name, community_name=None, source=source)
        conn.execute('INSERT OR REPLACE INTO temp_voice_community_names VALUES (?, ?, ?, ?, ?, ?)',
                     (channel_id, guild_id, owner_id, original_name, name, source))
    return dict(owner_id=owner_id, original_name=original_name, community_name=name, source=source)


def finish_community_clear(channel_id: int, owner_id: int, source: str) -> None:
    with connect_sqlite(STATS_DB) as conn:
        conn.execute('DELETE FROM temp_voice_community_names WHERE channel_id = ? AND owner_id = ? AND source = ? AND community_name IS NULL',
                     (channel_id, owner_id, source))


def tracked_ids(guild_id: int) -> list[int]:
    with connect_sqlite(STATS_DB) as conn:
        return [
            row[0]
            for row in conn.execute(
                "SELECT channel_id FROM temp_voice_channels WHERE guild_id = ?",
                (guild_id,),
            )
        ]


def owned_ids(guild_id: int, user_id: int) -> list[int]:
    with connect_sqlite(STATS_DB) as conn:
        return [
            row[0]
            for row in conn.execute(
                "SELECT channel_id FROM temp_voice_channels WHERE guild_id = ? AND creator_id = ? ORDER BY created_at DESC",
                (guild_id, user_id),
            )
        ]


def creator_id(channel_id: int) -> int | None:
    with connect_sqlite(STATS_DB) as conn:
        row = conn.execute(
            "SELECT creator_id FROM temp_voice_channels WHERE channel_id = ?",
            (channel_id,),
        ).fetchone()
    return row[0] if row else None


def pending_music() -> tuple[int, int] | None:
    """One primary instance. Store only the room and operation, never chat or a member list."""
    with connect_sqlite(STATS_DB) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='temp_voice_music'").fetchone():
            return None
        return conn.execute('SELECT channel_id, operation FROM temp_voice_music WHERE slot=1').fetchone()


def reserve_music(guild: int, room: int, owner: int, chat: int, operation: int) -> bool:
    # Baseline is always an absent individual overwrite. Never replace a pending removal.
    with connect_sqlite(STATS_DB) as conn:
        conn.execute('BEGIN IMMEDIATE')
        if not _has_bindings(conn):
            return False
        conn.execute('''CREATE TABLE IF NOT EXISTS temp_voice_music (
            slot INTEGER PRIMARY KEY CHECK(slot=1), channel_id INTEGER NOT NULL,
            operation INTEGER NOT NULL, applied INTEGER NOT NULL DEFAULT 0)''')
        return conn.execute('''INSERT OR IGNORE INTO temp_voice_music
            SELECT 1, channel_id, ?, 0 FROM temp_voice_channels JOIN temp_voice_games USING(channel_id)
            WHERE guild_id=? AND channel_id=? AND creator_id=? AND chat_id=?''',
                            (operation, guild, room, owner, chat)).rowcount == 1


def confirm_music(room: int, operation: int, *, rejected=False) -> None:
    with connect_sqlite(STATS_DB) as conn:
        if conn.execute('UPDATE temp_voice_music SET applied=? WHERE channel_id=? AND operation=?',
                        (-1 if rejected else 1, room, operation)).rowcount != 1:
            raise ValueError('Music reservation changed')


def music_result(room: int, operation: int) -> int:
    """-1: definitively rejected, 0: unresolved, 1: observed write."""
    with connect_sqlite(STATS_DB) as conn:
        row = conn.execute('SELECT applied FROM temp_voice_music WHERE channel_id=? AND operation=?',
                            (room, operation)).fetchone()
        if not row or row[0] not in (-1, 0, 1):
            raise ValueError("Music reservation changed")
        return row[0]


def finish_music(room: int, operation: int) -> None:
    with connect_sqlite(STATS_DB) as conn:
        conn.execute('DELETE FROM temp_voice_music WHERE channel_id=? AND operation=?', (room, operation))
