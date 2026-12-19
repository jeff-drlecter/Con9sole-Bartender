"""A daily coin receipt, separate from EXP and all existing activity rewards."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import secrets
import sqlite3
from zoneinfo import ZoneInfo

from core.sqlite_storage import connect_sqlite, enable_wal
from features.club_spectators import SpectatorStore

COINS = 10
DRINK_PRICE = 5
DICE_STAKE = 5  # Historical fixed-stake receipts only; new rounds require a stake.
TRIPLE_PAYOUT = 24
MAX_COIN_VALUE = (1 << 63) - 1
HK = ZoneInfo("Asia/Hong_Kong")  # Taiwan has the same daily boundary.


class InsufficientCoins(ValueError):
    """The member cannot fund a new game round; no random outcome occurred."""


class CoinBalanceOverflow(ValueError):
    """A wallet change cannot safely cover its SQLite INTEGER settlement bounds."""


class AdjustmentConflict(ValueError):
    """An adjustment request ID was already committed with different data."""


class StaleCoinPreview(ValueError):
    """Available coins changed after the administrator previewed the action."""


class _ExactCoinSum:
    """SQLite fallback aggregate: bounded memory, exact offsetting integers.

    Decimal TEXT crosses the SQLite callback boundary without forcing an
    overflowing lifetime subtotal into a signed 64-bit return value.
    """

    def __init__(self):
        self.total = 0

    def step(self, value):
        if value is not None:
            self.total += value

    def finalize(self):
        return str(self.total)


@dataclass(frozen=True)
class CoinAdjustment:
    guild: int
    actor: int
    target: int
    request_id: int
    delta: int
    reason: str
    adjusted_at: float
    before: int
    after: int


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
            SpectatorStore.schema(db)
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
            db.execute("""CREATE TABLE IF NOT EXISTS club_coin_blackjack (
                guild INTEGER NOT NULL, user INTEGER NOT NULL, round_id INTEGER NOT NULL,
                revision INTEGER NOT NULL CHECK(revision>=0),
                stake INTEGER NOT NULL CHECK(typeof(stake)='integer' AND stake>=1),
                status TEXT NOT NULL CHECK(status IN ('open','win','loss','push')),
                deck TEXT NOT NULL, player TEXT NOT NULL, dealer TEXT NOT NULL,
                delta INTEGER CHECK(delta IS NULL OR (typeof(delta)='integer' AND delta IN (-stake,0,stake))),
                balance INTEGER CHECK(balance IS NULL OR (typeof(balance)='integer' AND balance>=0)),
                CHECK((status='open' AND delta IS NULL AND balance IS NULL) OR
                    (status<>'open' AND delta IS NOT NULL AND balance IS NOT NULL)),
                PRIMARY KEY(guild,user,round_id))""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS club_blackjack_one_open
                ON club_coin_blackjack(guild,user) WHERE status='open'""")
            db.execute("""CREATE TABLE IF NOT EXISTS club_blackjack_openings (
                guild INTEGER NOT NULL, user INTEGER NOT NULL, opening_id INTEGER NOT NULL,
                round_id INTEGER NOT NULL, PRIMARY KEY(guild,user,opening_id),
                FOREIGN KEY(guild,user,round_id)
                    REFERENCES club_coin_blackjack(guild,user,round_id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS club_coin_adjustments (
                guild INTEGER NOT NULL, request_id INTEGER NOT NULL,
                actor INTEGER NOT NULL, target INTEGER NOT NULL,
                delta INTEGER NOT NULL CHECK(typeof(delta)='integer' AND delta<>0),
                reason TEXT NOT NULL CHECK(length(reason) BETWEEN 1 AND 500),
                adjusted_at REAL NOT NULL,
                balance_before TEXT NOT NULL CHECK(length(balance_before)>0 AND
                    balance_before NOT GLOB '*[^0-9]*'),
                balance_after INTEGER NOT NULL CHECK(typeof(balance_after)='integer' AND balance_after>=0),
                PRIMARY KEY(guild,request_id))""")
            db.execute("""CREATE INDEX IF NOT EXISTS club_coin_adjustments_target
                ON club_coin_adjustments(guild,target)""")
            db.execute(f"""CREATE TABLE IF NOT EXISTS club_self_drinks (
                guild INTEGER NOT NULL, user INTEGER NOT NULL, request_id INTEGER NOT NULL,
                day TEXT NOT NULL, price INTEGER NOT NULL CHECK(price IN (0,{DRINK_PRICE})),
                status TEXT NOT NULL CHECK(status IN ('pending','delivered','failed')),
                reserved_at REAL NOT NULL, finished_at REAL,
                PRIMARY KEY(guild,request_id))""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS club_self_drink_pending
                ON club_self_drinks(guild,user,day) WHERE status='pending'""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS club_self_drink_free
                ON club_self_drinks(guild,user,day) WHERE price=0 AND status='delivered'""")
            db.execute("""CREATE TABLE IF NOT EXISTS club_coin_duels (
                guild INTEGER NOT NULL, round_id INTEGER NOT NULL,
                challenger INTEGER NOT NULL, opponent INTEGER NOT NULL CHECK(opponent<>challenger),
                stake INTEGER NOT NULL CHECK(typeof(stake)='integer' AND stake>=1),
                origin INTEGER NOT NULL, created_at REAL NOT NULL,
                expires_at REAL NOT NULL CHECK(expires_at>created_at),
                status TEXT NOT NULL CHECK(status IN ('pending','settled','declined','expired')),
                challenger_roll INTEGER CHECK(challenger_roll BETWEEN 1 AND 6),
                opponent_roll INTEGER CHECK(opponent_roll BETWEEN 1 AND 6),
                challenger_delta INTEGER NOT NULL DEFAULT 0
                    CHECK(typeof(challenger_delta)='integer' AND challenger_delta IN (-stake,0,stake)),
                opponent_delta INTEGER NOT NULL DEFAULT 0 CHECK(opponent_delta=-challenger_delta),
                ended_at REAL, invite_claimed INTEGER NOT NULL DEFAULT 0 CHECK(invite_claimed IN (0,1)),
                result_claimed INTEGER NOT NULL DEFAULT 0 CHECK(result_claimed IN (0,1)),
                CHECK((status='settled' AND challenger_roll IS NOT NULL AND opponent_roll IS NOT NULL) OR
                    (status<>'settled' AND challenger_roll IS NULL AND opponent_roll IS NULL AND challenger_delta=0)),
                PRIMARY KEY(guild,round_id))""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS club_duel_one_outgoing
                ON club_coin_duels(guild,challenger) WHERE status='pending'""")
            db.execute("""CREATE INDEX IF NOT EXISTS club_duel_challenger
                ON club_coin_duels(guild,challenger,created_at)""")
            db.execute("""CREATE INDEX IF NOT EXISTS club_duel_opponent
                ON club_coin_duels(guild,opponent,status,created_at)""")
            db.execute("""CREATE INDEX IF NOT EXISTS club_duel_expiry
                ON club_coin_duels(guild,status,expires_at)""")

    def claim(self, guild: int, user: int, interaction: int, when: datetime) -> bool:
        day = local_day(when)
        with connect_sqlite(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            result = db.execute("""INSERT OR IGNORE INTO daily_checkins
                (guild,user,day,coins,interaction,credited_at) VALUES(?,?,?,?,?,?)""",
                (guild, user, day, COINS, interaction, when.timestamp()))
            if result.rowcount == 1:
                liability = self._wallet_liability(db, guild, user)
                if liability and self._balance(db, guild, user) + liability > MAX_COIN_VALUE:
                    raise CoinBalanceOverflow("Credit would exceed outstanding wallet liability limit")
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
            credits, net, blackjack, adjustments, duel_challenger, duel_opponent, held = db.execute("""SELECT
                (SELECT COALESCE(SUM(coins),0) FROM daily_checkins WHERE guild=? AND user=?) AS credits,
                (SELECT COALESCE(SUM(delta),0) FROM club_coin_dice WHERE guild=? AND user=?) AS net,
                (SELECT COALESCE(SUM(CASE WHEN status='open' THEN -stake ELSE delta END),0)
                    FROM club_coin_blackjack WHERE guild=? AND user=?) AS blackjack,
                (SELECT COALESCE(SUM(delta),0) FROM club_coin_adjustments
                    WHERE guild=? AND target=?) AS adjustments,
                (SELECT COALESCE(SUM(challenger_delta),0) FROM club_coin_duels
                    WHERE guild=? AND challenger=?) AS duel_challenger,
                (SELECT COALESCE(SUM(opponent_delta),0) FROM club_coin_duels
                    WHERE guild=? AND opponent=?) AS duel_opponent,
                (SELECT COALESCE(SUM(price),0) FROM club_self_drinks
                    WHERE guild=? AND user=? AND status='pending') AS held""",
                (guild, user) * 7).fetchone()
            # Add the aggregates as Python integers so SQLite never silently
            # promotes an overflowing integer addition to an imprecise REAL.
            return credits + net + blackjack + adjustments + duel_challenger + duel_opponent - held
        except sqlite3.OperationalError as error:
            if str(error) == "integer overflow":
                # Large grants/removals may cause a lifetime module subtotal or
                # an intermediate SUM to overflow although spendable coins are
                # valid. Keep native SUM fast normally, falling back only then.
                db.create_aggregate("club_exact_sum", 1, _ExactCoinSum)
                total = db.execute("""SELECT club_exact_sum(coins) FROM (
                    SELECT coins FROM daily_checkins WHERE guild=? AND user=?
                    UNION ALL SELECT delta FROM club_coin_dice WHERE guild=? AND user=?
                    UNION ALL SELECT CASE WHEN status='open' THEN -stake ELSE delta END
                        FROM club_coin_blackjack WHERE guild=? AND user=?
                    UNION ALL SELECT delta FROM club_coin_adjustments WHERE guild=? AND target=?
                    UNION ALL SELECT challenger_delta FROM club_coin_duels WHERE guild=? AND challenger=?
                    UNION ALL SELECT opponent_delta FROM club_coin_duels WHERE guild=? AND opponent=?
                    UNION ALL SELECT -price FROM club_self_drinks
                        WHERE guild=? AND user=? AND status='pending')""",
                    (guild, user) * 7).fetchone()[0]
                return int(total or "0")
            raise

    @staticmethod
    def _wallet_liability(db, guild: int, user: int) -> int:
        # Available balance already excludes the stake; a win returns it plus
        # one stake profit. At most one open hand exists for this owner.
        stake = db.execute("""SELECT stake FROM club_coin_blackjack
            WHERE guild=? AND user=? AND status='open'""", (guild, user)).fetchone()
        # A failed delivery releases its hold. Leave room for every such
        # refund even while a hand is open or a previous day is unresolved.
        held = db.execute("""SELECT COALESCE(SUM(price),0) FROM club_self_drinks
            WHERE guild=? AND user=? AND status='pending'""", (guild, user)).fetchone()[0]
        return (2 * stake[0] if stake else 0) + held

    def balance(self, guild: int, user: int) -> int:
        """Spendable credits plus settled game nets, less open stakes and holds."""
        with connect_sqlite(self.path) as db:
            return self._balance(db, guild, user)

    @staticmethod
    def _validate_adjustment_ids(*values):
        for value in values:
            if type(value) is not int or not 1 <= value <= MAX_COIN_VALUE:
                raise ValueError("Guild, actor, target and request IDs must be positive SQLite integers")

    @staticmethod
    def _validate_adjustment_delta(delta):
        if type(delta) is not int or delta == 0 or not -MAX_COIN_VALUE - 1 <= delta <= MAX_COIN_VALUE:
            raise ValueError("Adjustment must be a nonzero signed SQLite integer")

    @classmethod
    def _adjustment_after(cls, db, guild, target, before, delta):
        after = before + delta
        if after < 0:
            raise InsufficientCoins("Adjustment would remove more than available club coins")
        if after + cls._wallet_liability(db, guild, target) > MAX_COIN_VALUE:
            raise CoinBalanceOverflow("Adjustment exceeds wallet or outstanding wallet liability limit")
        return after

    def preview_adjustment(self, guild: int, target: int, delta: int) -> int:
        """Return the available balance for a valid adjustment, without writing."""
        self._validate_adjustment_ids(guild, target)
        self._validate_adjustment_delta(delta)
        with connect_sqlite(self.path) as db:
            db.execute("BEGIN")  # Balance and liability must share one read snapshot.
            before = self._balance(db, guild, target)
            self._adjustment_after(db, guild, target, before, delta)
            return before

    def adjust_coins(self, guild: int, actor: int, target: int, request_id: int,
                     delta: int, reason: str, when: datetime, expected_balance: int) -> CoinAdjustment:
        """Apply exactly the previewed signed adjustment, or replay its receipt.

        Callers authorize administrators and provide the confirmation timestamp. This
        storage boundary only validates/audits the request and wallet invariants.
        """
        self._validate_adjustment_ids(guild, actor, target, request_id)
        self._validate_adjustment_delta(delta)
        if type(expected_balance) is not int or expected_balance < 0:
            raise ValueError("Preview balance must be a nonnegative integer")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
            raise ValueError("Adjustment reason must contain 1 to 500 characters")
        local_day(when)  # Reject timezone-naive audit timestamps, as check-in does.
        adjusted_at = when.timestamp()
        data = (guild, actor, target, request_id, delta, reason, adjusted_at, expected_balance)
        with connect_sqlite(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            saved = db.execute("""SELECT guild,actor,target,request_id,delta,reason,adjusted_at,
                balance_before,balance_after FROM club_coin_adjustments
                WHERE guild=? AND request_id=?""", (guild, request_id)).fetchone()
            if saved is not None:
                saved = (*saved[:7], int(saved[7]), saved[8])
                # A second confirm has a new interaction time, but must return
                # the receipt (and original time) for the same approved preview.
                if saved[:6] != data[:6] or saved[7] != expected_balance:
                    raise AdjustmentConflict("Request ID already belongs to a different adjustment")
                return CoinAdjustment(*saved)
            if db.execute("""SELECT 1 FROM club_self_drinks WHERE guild=? AND request_id=?""",
                          (guild, request_id)).fetchone():
                raise AdjustmentConflict("Request ID already belongs to a drink")
            before = self._balance(db, guild, target)
            if before != expected_balance:
                raise StaleCoinPreview("Available balance changed; preview the adjustment again")
            after = self._adjustment_after(db, guild, target, before, delta)
            db.execute("""INSERT INTO club_coin_adjustments
                (guild,actor,target,request_id,delta,reason,adjusted_at,balance_before,balance_after)
                VALUES(?,?,?,?,?,?,?,?,?)""", (*data[:7], str(expected_balance), after))
            return CoinAdjustment(*data, after)

    def play_dice(self, guild: int, user: int, round_id: int, side: str, stake: int, *,
                  origin_channel: int = 0) -> DiceResult:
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
            if balance + multiplier * stake + self._wallet_liability(db, guild, user) > MAX_COIN_VALUE:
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
            SpectatorStore.pin(db, guild, user, "dice", round_id, origin_channel)
            return DiceResult(side, dice, balance, delta, stake)
