"""One retryable four-cup puzzle per member and Hong Kong day."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path
import secrets
import sqlite3

from core.sqlite_storage import connect_sqlite
from features.daily_checkin import HK


@dataclass(frozen=True)
class Daily:
    day: date
    seed: int
    solved: bool


def _current(db: sqlite3.Connection, guild_id: int, user_id: int) -> tuple[date, Daily | None]:
    # A callback may have waited for another writer across midnight.
    db.execute("BEGIN IMMEDIATE")
    db.execute("""CREATE TABLE IF NOT EXISTS bar_order_daily (
        guild INTEGER NOT NULL, user INTEGER NOT NULL, day TEXT NOT NULL,
        seed INTEGER NOT NULL, solved INTEGER NOT NULL CHECK(solved IN (0,1)),
        PRIMARY KEY(guild,user))""")
    row = db.execute("SELECT day,seed,solved FROM bar_order_daily WHERE guild=? AND user=?",
                     (guild_id, user_id)).fetchone()
    today = datetime.now(HK).date()
    return today, Daily(date.fromisoformat(row[0]), row[1], bool(row[2])) if row else None


def open_daily(path: str | Path, guild_id: int, user_id: int) -> Daily:
    with connect_sqlite(path) as db:
        today, current = _current(db, guild_id, user_id)
        if current:
            if current.day > today:
                raise ValueError("Cannot reopen an earlier puzzle day")
            if current.day == today:
                return current
        seed = secrets.randbits(63)
        db.execute("""INSERT INTO bar_order_daily (guild,user,day,seed,solved)
            VALUES (?,?,?,?,0) ON CONFLICT(guild,user) DO UPDATE SET
            day=excluded.day,seed=excluded.seed,solved=0""",
            (guild_id, user_id, today.isoformat(), seed))
        return Daily(today, seed, False)


def answer_daily(path: str | Path, guild_id: int, user_id: int,
                 daily: Daily, correct: bool) -> Daily | None:
    """Never open a puzzle from an answer, even if the original card expired."""
    with connect_sqlite(path) as db:
        today, current = _current(db, guild_id, user_id)
        if not current or current.day != today or daily.day != today or daily.seed != current.seed:
            return None
        if current.solved or not correct:
            return current
        db.execute("UPDATE bar_order_daily SET solved=1 WHERE guild=? AND user=?",
                   (guild_id, user_id))
        return replace(current, solved=True)
