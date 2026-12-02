from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from itertools import product
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from core.sqlite_storage import connect_sqlite
from features.daily_checkin import CheckinStore, DICE_STAKE, InsufficientCoins


NOW = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
RNG = "features.daily_checkin.secrets.randbelow"


class WalletDiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "coins.sqlite3"
        self.store = CheckinStore(self.path)

    def credit(self, guild=1, user=10, interaction=1, when=NOW):
        self.assertTrue(self.store.claim(guild, user, interaction, when))

    def round_count(self):
        with connect_sqlite(self.path) as db:
            return db.execute("SELECT COUNT(*) FROM club_coin_dice").fetchone()[0]

    def test_old_database_and_future_checkins_fund_wallet_without_changing_gross(self):
        legacy = Path(self.temp.name) / "legacy.sqlite3"
        # The pre-wallet schema/data are retained; there is no balance backfill.
        with sqlite3.connect(legacy) as db:
            db.execute("""CREATE TABLE daily_checkins (
                guild INTEGER NOT NULL, user INTEGER NOT NULL, day TEXT NOT NULL,
                coins INTEGER NOT NULL CHECK(coins=10), interaction INTEGER NOT NULL,
                credited_at REAL NOT NULL, receipt_message INTEGER,
                PRIMARY KEY(guild,user,day), UNIQUE(guild,interaction))""")
            db.executemany("INSERT INTO daily_checkins VALUES(?,?,?,?,?,?,?)", [
                (1, 10, "2026-12-01", 10, 1, NOW.timestamp()-86400, 55),
                (1, 10, "2026-12-02", 10, 2, NOW.timestamp(), None),
                (2, 10, "2026-12-02", 10, 2, NOW.timestamp(), None)])
        store = CheckinStore(legacy)
        self.assertEqual(store.balance(1, 10), 20)
        with patch(RNG, side_effect=[0, 1, 2]):
            result = store.play_dice(1, 10, 100, "big")
        self.assertEqual((result.dice, result.delta, result.balance), ((1, 2, 3), -5, 15))
        self.assertTrue(store.claim(1, 10, 3, NOW + timedelta(days=1)))
        self.assertFalse(store.claim(1, 10, 4, NOW + timedelta(days=1)))
        store = CheckinStore(legacy)
        self.assertEqual(store.balance(1, 10), 25)
        self.assertEqual(store.earned(1, 10), 30)
        self.assertEqual(store.receipt(1, 10, NOW - timedelta(days=1)), (10, 55))
        self.assertEqual(store.balance(2, 10), 10)
        self.assertEqual(store.balance(1, 11), 0)

    def test_all_216_rolls_both_sides_boundaries_and_triples(self):
        self.assertEqual(DICE_STAKE, 5)
        for index, dice in enumerate(product(range(1, 7), repeat=3), start=1):
            for side_index, side in enumerate(("small", "big")):
                guild = index * 2 + side_index
                with self.subTest(dice=dice, side=side):
                    self.credit(guild=guild)
                    with patch(RNG, side_effect=[die - 1 for die in dice]) as random:
                        result = self.store.play_dice(guild, 10, 100, side)
                    random.assert_has_calls([unittest.mock.call(6)] * 3)
                    self.assertEqual(random.call_count, 3)
                    # Every triple loses, including middle totals 6, 9, 12, 15.
                    selected = range(4, 11) if side == "small" else range(11, 18)
                    win = len(set(dice)) > 1 and sum(dice) in selected
                    self.assertEqual(result.dice, dice)
                    self.assertEqual(result.side, side)
                    self.assertEqual(result.delta, 5 if win else -5)
                    self.assertEqual(result.balance, 15 if win else 5)
                    self.assertEqual(self.store.balance(guild, 10), result.balance)
                    self.assertEqual(self.store.earned(guild, 10), 10)

    def test_lost_reply_restart_and_opposing_retry_return_original_settlement(self):
        self.credit()
        with patch(RNG, side_effect=[3, 4, 5]):
            original = self.store.play_dice(1, 10, 100, "big")
        self.assertEqual(original.balance, 15)
        self.store = CheckinStore(self.path)
        with patch(RNG, side_effect=[0, 0, 0]):
            self.store.play_dice(1, 10, 101, "small")
        self.credit(interaction=2, when=NOW + timedelta(days=1))
        self.assertEqual(self.store.balance(1, 10), 20)
        with patch(RNG, side_effect=AssertionError("replay rolled")):
            self.assertEqual(self.store.play_dice(1, 10, 100, "small"), original)
            self.assertEqual(self.store.play_dice(1, 10, 100, "big"), original)
        self.assertEqual(self.round_count(), 2)

    def test_simultaneous_opposing_buttons_only_roll_and_debit_once(self):
        self.credit()
        with patch(RNG, return_value=0) as random:
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(lambda n: CheckinStore(self.path).play_dice(
                    1, 10, 100, "big" if n % 2 else "small"), range(8)))
        self.assertTrue(all(result == results[0] for result in results))
        self.assertEqual(results[0].balance, 5)
        self.assertEqual(random.call_count, 3)
        self.assertEqual(self.round_count(), 1)
        self.assertEqual(self.store.balance(1, 10), 5)

    def test_simultaneous_different_rounds_cannot_spend_same_last_stake(self):
        self.credit()
        with patch(RNG, return_value=0):
            self.store.play_dice(1, 10, 99, "big")
        def play(round_id):
            try:
                return CheckinStore(self.path).play_dice(1, 10, round_id, "small")
            except InsufficientCoins:
                return None
        with patch(RNG, return_value=0) as random:
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(play, range(100, 108)))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual(random.call_count, 3)
        self.assertEqual(self.store.balance(1, 10), 0)
        self.assertEqual(self.round_count(), 2)
        # A settled receipt remains retrievable even at a zero current balance.
        winner = next(result for result in results if result is not None)
        round_id = 100 + results.index(winner)
        with patch(RNG, side_effect=AssertionError("replay rolled")):
            self.assertEqual(self.store.play_dice(1, 10, round_id, "big"), winner)

    def test_guild_user_and_round_id_are_isolated(self):
        for guild, user, interaction in ((1, 10, 1), (1, 11, 2), (2, 10, 1)):
            self.credit(guild, user, interaction)
        with patch(RNG, side_effect=[0, 1, 2] * 3):
            first = self.store.play_dice(1, 10, 100, "small")
            second = self.store.play_dice(1, 11, 100, "big")
            third = self.store.play_dice(2, 10, 100, "big")
        self.assertEqual([first.balance, second.balance, third.balance], [15, 5, 5])
        self.assertEqual(self.round_count(), 3)
        self.assertEqual(self.store.balance(2, 11), 0)

    def test_insufficient_invalid_and_rollback_do_not_create_outcome(self):
        with patch(RNG, side_effect=AssertionError("must not roll")):
            with self.assertRaises(InsufficientCoins):
                self.store.play_dice(1, 10, 100, "small")
            with self.assertRaises(ValueError):
                self.store.play_dice(1, 10, 100, "other")
        self.assertEqual(self.round_count(), 0)
        self.credit()
        with patch(RNG, side_effect=[0, OSError("entropy source unavailable")]):
            with self.assertRaises(OSError):
                self.store.play_dice(1, 10, 100, "small")
        self.assertEqual(self.store.balance(1, 10), 10)
        self.assertEqual(self.round_count(), 0)
        with patch(RNG, side_effect=[0, 1, 2]):
            self.assertEqual(self.store.play_dice(1, 10, 100, "small").balance, 15)

    def test_checkin_and_round_writes_serialize_without_losing_credit(self):
        self.credit()
        def operation(index):
            store = CheckinStore(self.path)
            if index == 0:
                return store.claim(1, 10, 2, NOW + timedelta(days=1))
            return store.play_dice(1, 10, 100, "small")
        with patch(RNG, return_value=0):
            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(operation, range(8)))
        self.assertEqual(self.store.balance(1, 10), 15)
        self.assertEqual(self.store.earned(1, 10), 20)
        self.assertEqual(self.round_count(), 1)

    def test_failed_outcome_write_rolls_back_and_can_be_retried(self):
        self.credit()
        with connect_sqlite(self.path) as db:
            db.execute("""CREATE TRIGGER reject_round BEFORE INSERT ON club_coin_dice
                BEGIN SELECT RAISE(ABORT, 'synthetic storage failure'); END""")
        with patch(RNG, side_effect=[0, 1, 2]):
            with self.assertRaises(sqlite3.IntegrityError):
                self.store.play_dice(1, 10, 100, "small")
        self.store = CheckinStore(self.path)
        self.assertEqual(self.store.balance(1, 10), 10)
        self.assertEqual(self.round_count(), 0)
        with connect_sqlite(self.path) as db:
            db.execute("DROP TRIGGER reject_round")
        with patch(RNG, side_effect=[3, 4, 5]):
            result = self.store.play_dice(1, 10, 100, "big")
        self.assertEqual((result.dice, result.balance), ((4, 5, 6), 15))
        self.assertEqual(CheckinStore(self.path).balance(1, 10), 15)


if __name__ == "__main__":
    unittest.main()
