"""A daily coin receipt, separate from EXP and all existing activity rewards."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import secrets
import sqlite3
from zoneinfo import ZoneInfo

from core.sqlite_storage import connect_sqlite, enable_wal

COINS = 10
DICE_STAKE = 5  # Historical fixed-stake receipts only; new rounds require a stake.
TRIPLE_PAYOUT = 24
MAX_COIN_VALUE = (1 << 63) - 1
HK = ZoneInfo("Asia/Hong_Kong")  # Taiwan has the same daily boundary.


class InsufficientCoins(ValueError):
    """The member cannot fund a new dice round; no dice have been rolled."""


class CoinBalanceOverflow(ValueError):
    """The potential settlement cannot fit a SQLite INTEGER; no roll occurred."""


@dataclass(frozen=True)
class DiceResult:
    side: str
    dice: tuple[int, int, int]
    balance: int
    delta: int
    stake: int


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
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS daily_checkins (
                guild INTEGER NOT NULL, user INTEGER NOT NULL, day TEXT NOT NULL,
                coins INTEGER NOT NULL CHECK(coins=10), interaction INTEGER NOT NULL,
                credited_at REAL NOT NULL, receipt_message INTEGER,
                PRIMARY KEY(guild,user,day), UNIQUE(guild,interaction))""")
            columns = {column[1] for column in db.execute("PRAGMA table_info(club_coin_dice)")}
            migrate = bool(columns) and "stake" not in columns
            if migrate:
                db.execute("ALTER TABLE club_coin_dice RENAME TO club_coin_dice_fixed_stake")
            db.execute(f"""CREATE TABLE IF NOT EXISTS club_coin_dice (
                guild INTEGER NOT NULL, user INTEGER NOT NULL, round_id INTEGER NOT NULL,
                side TEXT NOT NULL CHECK(side IN ('big','small','triple')),
                die1 INTEGER NOT NULL CHECK(die1 BETWEEN 1 AND 6),
                die2 INTEGER NOT NULL CHECK(die2 BETWEEN 1 AND 6),
                die3 INTEGER NOT NULL CHECK(die3 BETWEEN 1 AND 6),
                stake INTEGER NOT NULL CHECK(typeof(stake)='integer' AND stake>=1),
                delta INTEGER NOT NULL CHECK(typeof(delta)='integer' AND
                    (delta=-stake OR (side='triple' AND delta={TRIPLE_PAYOUT}*stake)
                        OR (side IN ('big','small') AND delta=stake))),
                balance INTEGER NOT NULL CHECK(typeof(balance)='integer' AND balance>=0),
                PRIMARY KEY(guild,user,round_id))""")
            if migrate:
                db.execute("""INSERT INTO club_coin_dice
                    (guild,user,round_id,side,die1,die2,die3,stake,delta,balance)
                    SELECT guild,user,round_id,side,die1,die2,die3,?,delta,balance
                    FROM club_coin_dice_fixed_stake""", (DICE_STAKE,))
                db.execute("DROP TABLE club_coin_dice_fixed_stake")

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
        try:
            credits, net = db.execute("""SELECT
                (SELECT COALESCE(SUM(coins),0) FROM daily_checkins WHERE guild=? AND user=?) AS credits,
                (SELECT COALESCE(SUM(delta),0) FROM club_coin_dice WHERE guild=? AND user=?) AS net""",
                (guild, user, guild, user)).fetchone()
            # Add the two aggregates as Python integers so SQLite never silently
            # promotes an overflowing integer addition to an imprecise REAL.
            return credits + net
        except sqlite3.OperationalError as error:
            if str(error) == "integer overflow":
                raise CoinBalanceOverflow("Wallet ledger exceeds SQLite INTEGER max") from error
            raise

    def balance(self, guild: int, user: int) -> int:
        """Spendable check-in credits plus settled game net results."""
        with connect_sqlite(self.path) as db:
            return self._balance(db, guild, user)

    def play_dice(self, guild: int, user: int, round_id: int, side: str, stake: int) -> DiceResult:
        """Settle one opening interaction once, including opposing-button retries.

        The original side, secure roll and balance at settlement are committed
        together. A lost reply or restart returns that exact receipt, even after
        another round/check-in has changed the member's current balance.
        """
        with connect_sqlite(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            saved = db.execute("""SELECT side,die1,die2,die3,balance,delta,stake
                FROM club_coin_dice WHERE guild=? AND user=? AND round_id=?""",
                (guild, user, round_id)).fetchone()
            if saved is not None:
                return DiceResult(saved[0], tuple(saved[1:4]), saved[4], saved[5], saved[6])
            if side not in ("big", "small", "triple"):
                raise ValueError("Dice side must be 'big', 'small' or 'triple'")
            if type(stake) is not int or not 1 <= stake <= MAX_COIN_VALUE:
                raise ValueError("Stake must be a whole integer from 1 to SQLite INTEGER max")
            balance = self._balance(db, guild, user)
            if balance < stake:
                raise InsufficientCoins("The stake exceeds the available club coins")
            multiplier = TRIPLE_PAYOUT if side == "triple" else 1
            if balance + multiplier * stake > MAX_COIN_VALUE:
                raise CoinBalanceOverflow("Potential winnings exceed SQLite INTEGER max")
            dice = tuple(secrets.randbelow(6) + 1 for _ in range(3))
            total = sum(dice)
            triple = len(set(dice)) == 1
            wins = triple if side == "triple" else not triple and (
                (side == "small" and 4 <= total <= 10) or
                (side == "big" and 11 <= total <= 17))
            delta = multiplier * stake if wins else -stake
            balance += delta
            db.execute("""INSERT INTO club_coin_dice
                (guild,user,round_id,side,die1,die2,die3,stake,delta,balance)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (guild, user, round_id, side, *dice, stake, delta, balance))
            return DiceResult(side, dice, balance, delta, stake)
