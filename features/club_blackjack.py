"""Private, resumable even-money blackjack using the shared club-coin wallet.

Only hit/stand are supported. Naturals also pay even money; dealer stands on all
17s. Stored decks never leave this module's display snapshots.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import secrets
import sqlite3

from core.sqlite_storage import connect_sqlite
from features.club_spectators import SpectatorStore
from features.daily_checkin import CheckinStore, CoinBalanceOverflow, InsufficientCoins, MAX_COIN_VALUE


def _new_deck() -> list[str]:
    deck = [rank + suit for suit in "♠♥♦♣"
            for rank in ("A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K")]
    secrets.SystemRandom().shuffle(deck)
    return deck


def hand_total(cards: tuple[str, ...] | list[str]) -> tuple[int, bool]:
    aces = sum(card[:-1] == "A" for card in cards)
    total = sum(11 if card[:-1] == "A" else 10 if card[:-1] in ("J", "Q", "K")
                else int(card[:-1]) for card in cards)
    soft_aces = aces
    while total > 21 and soft_aces:
        total -= 10
        soft_aces -= 1
    return total, soft_aces > 0


def _natural(cards) -> bool:
    return len(cards) == 2 and hand_total(cards)[0] == 21


@dataclass(frozen=True)
class BlackjackHand:
    round_id: int
    revision: int
    status: str
    stake: int
    player: tuple[str, ...]
    dealer: tuple[str, ...]
    dealer_hidden: bool
    player_total: int
    dealer_total: int
    player_soft: bool
    dealer_soft: bool
    player_natural: bool
    dealer_natural: bool
    balance: int
    delta: int


class BlackjackStore:
    def __init__(self, path: str | Path | CheckinStore):
        if isinstance(path, CheckinStore):
            self.path = path.path
        else:
            self.path = Path(path)
            CheckinStore(self.path)  # Also support standalone private previews.

    def _connect(self):
        db = connect_sqlite(self.path)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _find(db, guild, user, round_id):
        return db.execute("""SELECT * FROM club_coin_blackjack
            WHERE guild=? AND user=? AND round_id=?""", (guild, user, round_id)).fetchone()

    @staticmethod
    def _snapshot(db, row) -> BlackjackHand:
        player = tuple(json.loads(row["player"]))
        hidden = row["status"] == "open"
        dealer = tuple(json.loads(row["dealer"]))
        if hidden:
            dealer = dealer[:1]
        player_total, player_soft = hand_total(player)
        dealer_total, dealer_soft = hand_total(dealer)
        balance = (CheckinStore._balance(db, row["guild"], row["user"])
                   if hidden else row["balance"])
        return BlackjackHand(row["round_id"], row["revision"], row["status"], row["stake"],
                             player, dealer, hidden, player_total, dealer_total,
                             player_soft, dealer_soft, _natural(player),
                             False if hidden else _natural(dealer), balance, row["delta"] or 0)

    def active(self, guild: int, user: int) -> BlackjackHand | None:
        with self._connect() as db:
            db.execute("BEGIN")
            row = db.execute("""SELECT * FROM club_coin_blackjack
                WHERE guild=? AND user=? AND status='open'""", (guild, user)).fetchone()
            return self._snapshot(db, row) if row else None

    def get(self, guild: int, user: int, round_id: int) -> BlackjackHand | None:
        with self._connect() as db:
            db.execute("BEGIN")
            row = self._find(db, guild, user, round_id)
            return self._snapshot(db, row) if row else None

    @staticmethod
    def _save(db, row, player, dealer, deck, status, revision):
        delta = {"open": None, "win": row["stake"], "loss": -row["stake"], "push": 0}[status]
        balance = None
        if status != "open":
            # The open stake has already been removed from available balance.
            balance = CheckinStore._balance(db, row["guild"], row["user"]) + row["stake"] + delta
            if not 0 <= balance <= MAX_COIN_VALUE:
                raise CoinBalanceOverflow("Blackjack settlement exceeds SQLite INTEGER bounds")
            deck = []  # No future draw: retain only the cards needed for the receipt.
        db.execute("""UPDATE club_coin_blackjack
            SET player=?,dealer=?,deck=?,status=?,revision=?,delta=?,balance=?
            WHERE guild=? AND user=? AND round_id=?""",
            (json.dumps(player), json.dumps(dealer), json.dumps(deck), status, revision, delta, balance,
             row["guild"], row["user"], row["round_id"]))

    @staticmethod
    def _finish(player, dealer, deck):
        player_total = hand_total(player)[0]
        if player_total > 21:
            return "loss"
        while hand_total(dealer)[0] < 17:
            dealer.append(deck.pop(0))
        dealer_total = hand_total(dealer)[0]
        if dealer_total > 21 or player_total > dealer_total:
            return "win"
        return "push" if player_total == dealer_total else "loss"

    def begin(self, guild: int, user: int, round_id: int, stake: int, *, origin_channel: int = 0) -> BlackjackHand:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            alias = db.execute("""SELECT round_id FROM club_blackjack_openings
                WHERE guild=? AND user=? AND opening_id=?""", (guild, user, round_id)).fetchone()
            if alias:
                return self._snapshot(db, self._find(db, guild, user, alias[0]))
            active = db.execute("""SELECT * FROM club_coin_blackjack
                WHERE guild=? AND user=? AND status='open'""", (guild, user)).fetchone()
            if active:
                db.execute("INSERT INTO club_blackjack_openings VALUES(?,?,?,?)",
                           (guild, user, round_id, active["round_id"]))
                return self._snapshot(db, active)
            if type(stake) is not int or not 1 <= stake <= MAX_COIN_VALUE:
                raise ValueError("Stake must be a whole integer from 1 to SQLite INTEGER max")
            balance = CheckinStore._balance(db, guild, user)
            if balance < stake:
                raise InsufficientCoins("The stake exceeds the available club coins")
            if balance + stake + CheckinStore._wallet_liability(db, guild, user) > MAX_COIN_VALUE:
                raise CoinBalanceOverflow("Potential blackjack winnings exceed SQLite INTEGER max")
            deck = _new_deck()
            player, dealer = [deck.pop(0)], [deck.pop(0)]
            player.append(deck.pop(0))
            dealer.append(deck.pop(0))
            db.execute("""INSERT INTO club_coin_blackjack
                (guild,user,round_id,revision,stake,status,deck,player,dealer)
                VALUES(?,?,?,0,?,'open',?,?,?)""",
                (guild, user, round_id, stake, json.dumps(deck), json.dumps(player), json.dumps(dealer)))
            db.execute("INSERT INTO club_blackjack_openings VALUES(?,?,?,?)", (guild, user, round_id, round_id))
            # Scope is committed with the initial debit, never inferred on resume.
            SpectatorStore.pin(db, guild, user, "blackjack", round_id, origin_channel)
            row = self._find(db, guild, user, round_id)
            if _natural(player) or _natural(dealer):
                status = ("push" if _natural(player) and _natural(dealer)
                          else "win" if _natural(player) else "loss")
                self._save(db, row, player, dealer, deck, status, 0)
                row = self._find(db, guild, user, round_id)
            return self._snapshot(db, row)

    def act(self, guild: int, user: int, round_id: int,
            expected_revision: int, action: str) -> BlackjackHand:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._find(db, guild, user, round_id)
            if row is None:
                raise KeyError("No owned blackjack hand")
            if row["status"] != "open" or row["revision"] != expected_revision:
                return self._snapshot(db, row)
            if action not in ("hit", "stand"):
                raise ValueError("Blackjack action must be 'hit' or 'stand'")
            player, dealer, deck = (json.loads(row[key]) for key in ("player", "dealer", "deck"))
            if action == "hit":
                player.append(deck.pop(0))
            status = "open"
            if action == "stand" or hand_total(player)[0] >= 21:
                status = self._finish(player, dealer, deck)
            self._save(db, row, player, dealer, deck, status, row["revision"] + 1)
            return self._snapshot(db, self._find(db, guild, user, round_id))
