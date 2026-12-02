"""A daily coin receipt, separate from EXP and all existing activity rewards."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from core.sqlite_storage import connect_sqlite, enable_wal

COINS = 10
HK = ZoneInfo("Asia/Hong_Kong")  # Taiwan has the same daily boundary.


def local_day(when: datetime) -> str:
    if when.tzinfo is None:
        raise ValueError("Check-in time must include its timezone")
    return when.astimezone(HK).date().isoformat()


class CheckinStore:
    """One committed row is both the coin credit and the single send claim.

    An unresolved send is deliberately never retried: Discord may have accepted
    it before a timeout/restart. This trades receipt availability for avoiding
    duplicate public receipts. No names or message content are retained.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        with connect_sqlite(self.path) as db:
            enable_wal(db)
            db.execute("""CREATE TABLE IF NOT EXISTS daily_checkins (
                guild INTEGER NOT NULL, user INTEGER NOT NULL, day TEXT NOT NULL,
                coins INTEGER NOT NULL CHECK(coins=10), interaction INTEGER NOT NULL,
                credited_at REAL NOT NULL, receipt_message INTEGER,
                PRIMARY KEY(guild,user,day), UNIQUE(guild,interaction))""")

    def claim(self, guild: int, user: int, interaction: int, when: datetime) -> bool:
        day = local_day(when)
        with connect_sqlite(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            result = db.execute("""INSERT OR IGNORE INTO daily_checkins
                (guild,user,day,coins,interaction,credited_at) VALUES(?,?,?,?,?,?)""",
                (guild, user, day, COINS, interaction, when.timestamp()))
            return result.rowcount == 1

    def delivered(self, guild: int, user: int, when: datetime, message: int) -> None:
        with connect_sqlite(self.path) as db:
            db.execute("""UPDATE daily_checkins SET receipt_message=?
                WHERE guild=? AND user=? AND day=? AND receipt_message IS NULL""",
                (message, guild, user, local_day(when)))

    def receipt(self, guild: int, user: int, when: datetime) -> tuple | None:
        with connect_sqlite(self.path) as db:
            return db.execute("""SELECT coins,receipt_message FROM daily_checkins
                WHERE guild=? AND user=? AND day=?""", (guild, user, local_day(when))).fetchone()

    def earned(self, guild: int, user: int) -> int:
        """Only recorded check-in earnings; this is not a spendable wallet balance."""
        with connect_sqlite(self.path) as db:
            return db.execute("SELECT COALESCE(SUM(coins),0) FROM daily_checkins WHERE guild=? AND user=?",
                              (guild, user)).fetchone()[0]
