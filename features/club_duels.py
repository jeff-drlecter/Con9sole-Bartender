"""Finite, consent-based d6 duels with atomic zero-sum club-coin settlement.

The UI verifies current membership/access and the stored origin before showing
or publishing a card. Store claims commit before transport; uncertain public
delivery is deliberately never retried. Pending invitations reserve no funds.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import secrets
import sqlite3
import time

from core.sqlite_storage import connect_sqlite
from features.daily_checkin import CheckinStore, CoinBalanceOverflow, InsufficientCoins, MAX_COIN_VALUE

DUEL_TTL_SECONDS = 120
DUEL_COOLDOWN_SECONDS = 30
MAX_INCOMING_DUELS = 3
RECENT_DUELS = 3


class DuelError(ValueError):
    """Malformed, unauthorized, conflicting or rate-limited duel request."""


@dataclass(frozen=True)
class Duel:
    guild: int
    challenger: int
    opponent: int
    round_id: int
    stake: int
    origin: int
    status: str
    challenger_roll: int | None
    opponent_roll: int | None
    created_at: float
    expires_at: float


def _ids(*values):
    if any(type(value) is not int or not 1 <= value <= MAX_COIN_VALUE for value in values):
        raise DuelError("邀請資料無效，請重新開啟鬥大點數。")


def _now(value):
    if type(value) not in (int, float) or not 0 <= value <= 253402300000 or not math.isfinite(value):
        raise DuelError("邀請時間無效，請重新開啟鬥大點數。")
    return float(value)


def _roll_d6() -> int:
    return secrets.randbelow(6) + 1


class DuelStore:
    def __init__(self, wallet: CheckinStore):
        self.wallet = wallet
        self.path = wallet.path

    def _connect(self):
        db = connect_sqlite(self.path)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _find(db, guild, round_id):
        return db.execute("SELECT * FROM club_coin_duels WHERE guild=? AND round_id=?",
                          (guild, round_id)).fetchone()

    @staticmethod
    def _view(row) -> Duel:
        return Duel(*(row[key] for key in Duel.__dataclass_fields__))

    @staticmethod
    def _expire(db, guild, now):
        # Expiry happened at the deadline, not whenever a later screen discovers
        # it. In particular, a late invite must not keep restarting cooldown.
        db.execute("""UPDATE club_coin_duels SET status='expired',ended_at=expires_at
            WHERE guild=? AND status='pending' AND expires_at<=?""", (guild, now))

    @staticmethod
    def _funded(db, guild, user, stake):
        balance = CheckinStore._balance(db, guild, user)
        if balance < stake:
            raise InsufficientCoins("Both players must have the available duel stake")
        if balance + stake + CheckinStore._blackjack_liability(db, guild, user) > MAX_COIN_VALUE:
            raise CoinBalanceOverflow("Potential duel winnings exceed wallet or hand liability limit")

    def get(self, guild: int, round_id: int) -> Duel | None:
        """Read immutable origin/participants; caller must gate their visibility."""
        _ids(guild, round_id)
        with self._connect() as db:
            row = self._find(db, guild, round_id)
            return self._view(row) if row else None

    def invite(self, guild: int, challenger: int, opponent: int, round_id: int,
               stake: int, origin: int, now: float) -> Duel:
        _ids(guild, challenger, opponent, round_id, origin)
        now = _now(now)
        if challenger == opponent:
            raise DuelError("請選擇另一位玩家，不能向自己發起邀請。")
        if type(stake) is not int or not 1 <= stake <= MAX_COIN_VALUE:
            raise DuelError("注碼必須是 1 或以上的整數，並在金幣上限以內。")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire(db, guild, now)
            row = self._find(db, guild, round_id)
            if row:
                if tuple(row[key] for key in ("challenger", "opponent", "stake", "origin")) != (
                        challenger, opponent, stake, origin):
                    raise DuelError("此開局紀錄與目前資料不一致，請重新開啟鬥大點數。")
                return self._view(row)
            if db.execute("""SELECT 1 FROM club_coin_duels
                    WHERE guild=? AND challenger=? AND status='pending'""", (guild, challenger)).fetchone():
                raise DuelError("你仍有一個等待回應的邀請，請等待對方回應或到期。")
            last = db.execute("""SELECT MAX(ended_at) FROM club_coin_duels
                WHERE guild=? AND challenger=? AND status IN ('declined','expired')""",
                (guild, challenger)).fetchone()[0]
            if last is not None and now < last + DUEL_COOLDOWN_SECONDS:
                raise DuelError("上個邀請被拒絕或到期後，需等待 30 秒才能再次發起。")
            count = db.execute("""SELECT COUNT(*) FROM club_coin_duels
                WHERE guild=? AND opponent=? AND status='pending'""", (guild, opponent)).fetchone()[0]
            if count >= MAX_INCOMING_DUELS:
                raise DuelError("對方已有 3 個等待回應的邀請，請稍後再試。")
            self._funded(db, guild, challenger, stake)
            db.execute("""INSERT INTO club_coin_duels
                (guild,round_id,challenger,opponent,stake,origin,created_at,expires_at,status)
                VALUES(?,?,?,?,?,?,?,?,'pending')""",
                (guild, round_id, challenger, opponent, stake, origin, now, now + DUEL_TTL_SECONDS))
            return self._view(self._find(db, guild, round_id))

    def respond(self, guild: int, actor: int, round_id: int, accept: bool, now: float) -> Duel:
        _ids(guild, actor, round_id)
        now = _now(now)
        if type(accept) is not bool:
            raise DuelError("回應資料無效，請重新開啟鬥大點數。")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._find(db, guild, round_id)
            if row is None or row["opponent"] != actor:
                raise DuelError("只有獲邀玩家可以接受或拒絕這個邀請。")
            self._expire(db, guild, now)
            row = self._find(db, guild, round_id)
            if row["status"] != "pending":
                return self._view(row)
            if now < row["created_at"]:
                raise DuelError("回應時間與邀請不一致，請重新開啟鬥大點數。")
            if not accept:
                db.execute("""UPDATE club_coin_duels SET status='declined',ended_at=?
                    WHERE guild=? AND round_id=?""", (now, guild, round_id))
            else:
                for user in (row["challenger"], row["opponent"]):
                    self._funded(db, guild, user, row["stake"])
                challenger_roll, opponent_roll = _roll_d6(), _roll_d6()
                delta = row["stake"] * ((challenger_roll > opponent_roll) - (challenger_roll < opponent_roll))
                db.execute("""UPDATE club_coin_duels SET status='settled',ended_at=?,
                    challenger_roll=?,opponent_roll=?,challenger_delta=?,opponent_delta=?
                    WHERE guild=? AND round_id=?""",
                    (now, challenger_roll, opponent_roll, delta, -delta, guild, round_id))
            return self._view(self._find(db, guild, round_id))

    def incoming(self, guild: int, actor: int, now: float) -> list[Duel]:
        _ids(guild, actor)
        now = _now(now)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire(db, guild, now)
            return [self._view(row) for row in db.execute("""SELECT * FROM club_coin_duels
                WHERE guild=? AND opponent=? AND status='pending' ORDER BY created_at DESC,round_id DESC""",
                (guild, actor))]

    def recent(self, guild: int, actor: int, now: float) -> list[Duel]:
        _ids(guild, actor)
        now = _now(now)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire(db, guild, now)
            return [self._view(row) for row in db.execute("""SELECT * FROM club_coin_duels
                WHERE guild=? AND (challenger=? OR opponent=?)
                ORDER BY created_at DESC,round_id DESC LIMIT ?""", (guild, actor, actor, RECENT_DUELS))]

    def claim_invite_once(self, guild: int, round_id: int, now: float | None = None) -> bool:
        _ids(guild, round_id)
        now = _now(time.time() if now is None else now)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire(db, guild, now)
            return db.execute("""UPDATE club_coin_duels SET invite_claimed=1
                WHERE guild=? AND round_id=? AND status='pending' AND invite_claimed=0 AND created_at<=?""",
                (guild, round_id, now)).rowcount == 1

    def claim_once(self, guild: int, round_id: int) -> bool:
        _ids(guild, round_id)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return db.execute("""UPDATE club_coin_duels SET result_claimed=1
                WHERE guild=? AND round_id=? AND status='settled' AND result_claimed=0""",
                (guild, round_id)).rowcount == 1
