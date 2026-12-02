"""A daily coin receipt, separate from EXP and all existing activity rewards."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import secrets
from zoneinfo import ZoneInfo

from core.sqlite_storage import connect_sqlite, enable_wal

COINS = 10
DICE_STAKE = 5
HK = ZoneInfo("Asia/Hong_Kong")  # Taiwan has the same daily boundary.


class InsufficientCoins(ValueError):
    """The member cannot fund a new dice round; no dice have been rolled."""


@dataclass(frozen=True)
class DiceResult:
    side: str
    dice: tuple[int, int, int]
    balance: int
    delta: int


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
            db.execute("""CREATE TABLE IF NOT EXISTS club_coin_dice (
                guild INTEGER NOT NULL, user INTEGER NOT NULL, round_id INTEGER NOT NULL,
                side TEXT NOT NULL CHECK(side IN ('big','small')),
                die1 INTEGER NOT NULL CHECK(die1 BETWEEN 1 AND 6),
                die2 INTEGER NOT NULL CHECK(die2 BETWEEN 1 AND 6),
                die3 INTEGER NOT NULL CHECK(die3 BETWEEN 1 AND 6),
                delta INTEGER NOT NULL CHECK(delta IN (-5,5)),
                balance INTEGER NOT NULL CHECK(balance>=0),
                PRIMARY KEY(guild,user,round_id))""")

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

    @staticmethod
    def _balance(db, guild: int, user: int) -> int:
        # One statement gives balance() a consistent snapshot, while rounds and
        # check-in claims serialize their writes with BEGIN IMMEDIATE. Keeping
        # credits in the original ledger includes both old and future claims
        # without a migration/backfill or a second credit that could drift.
        return db.execute("""SELECT
            (SELECT COALESCE(SUM(coins),0) FROM daily_checkins WHERE guild=? AND user=?) +
            (SELECT COALESCE(SUM(delta),0) FROM club_coin_dice WHERE guild=? AND user=?)""",
            (guild, user, guild, user)).fetchone()[0]

    def balance(self, guild: int, user: int) -> int:
        """Spendable check-in credits plus settled game net results."""
        with connect_sqlite(self.path) as db:
            return self._balance(db, guild, user)

    def play_dice(self, guild: int, user: int, round_id: int, side: str) -> DiceResult:
        """Settle one opening interaction once, including opposing-button retries.

        The original side, secure roll and balance at settlement are committed
        together. A lost reply or restart returns that exact receipt, even after
        another round/check-in has changed the member's current balance.
        """
        if side not in ("big", "small"):
            raise ValueError("Dice side must be 'big' or 'small'")
        with connect_sqlite(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            saved = db.execute("""SELECT side,die1,die2,die3,balance,delta
                FROM club_coin_dice WHERE guild=? AND user=? AND round_id=?""",
                (guild, user, round_id)).fetchone()
            if saved is not None:
                return DiceResult(saved[0], tuple(saved[1:4]), saved[4], saved[5])
            balance = self._balance(db, guild, user)
            if balance < DICE_STAKE:
                raise InsufficientCoins("At least 5 club coins are required")
            dice = tuple(secrets.randbelow(6) + 1 for _ in range(3))
            total = sum(dice)
            wins = len(set(dice)) != 1 and (
                (side == "small" and 4 <= total <= 10) or
                (side == "big" and 11 <= total <= 17))
            delta = DICE_STAKE if wins else -DICE_STAKE
            balance += delta
            db.execute("""INSERT INTO club_coin_dice
                (guild,user,round_id,side,die1,die2,die3,delta,balance)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (guild, user, round_id, side, *dice, delta, balance))
            return DiceResult(side, dice, balance, delta)
