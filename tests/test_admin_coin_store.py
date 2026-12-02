from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from core.sqlite_storage import connect_sqlite
from features.club_blackjack import BlackjackStore
from features.daily_checkin import (
    AdjustmentConflict, CheckinStore, CoinBalanceOverflow, InsufficientCoins,
    MAX_COIN_VALUE, StaleCoinPreview,
)


NOW = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)


def deck_with(*first):
    deck = [rank + suit for suit in "♠♥♦♣"
            for rank in ("A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K")]
    return list(first) + [card for card in deck if card not in first]


class AdminCoinStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "coins.sqlite3"
        self.store = CheckinStore(self.path)
        self.assertTrue(self.store.claim(1, 10, 1, NOW))

    def adjust(self, **changes):
        data = dict(guild=1, actor=50, target=10, request_id=100, delta=5,
                    reason="合成測試調整", when=NOW, expected_balance=10)
        data.update(changes)
        return self.store.adjust_coins(**data)

    def count(self):
        with connect_sqlite(self.path) as db:
            return db.execute("SELECT COUNT(*) FROM club_coin_adjustments").fetchone()[0]

    def test_signed_audit_and_restart_replay_preserve_original_receipt(self):
        first = self.adjust(reason="  保留原有原因文字  ")
        self.assertEqual((first.guild, first.actor, first.target, first.request_id), (1, 50, 10, 100))
        self.assertEqual((first.before, first.after, first.delta, first.adjusted_at), (10, 15, 5, NOW.timestamp()))
        second = self.adjust(request_id=101, delta=-4, expected_balance=15)
        self.assertEqual((second.before, second.after), (15, 11))
        self.store = CheckinStore(self.path)
        self.assertEqual(self.adjust(reason="  保留原有原因文字  "), first)
        self.assertEqual(self.store.balance(1, 10), 11)
        self.assertEqual(self.store.earned(1, 10), 10)
        self.assertEqual(self.store.receipt(1, 10, NOW), (10, None))
        self.assertEqual(self.count(), 2)

    def test_same_request_rejects_every_changed_preview_field(self):
        self.adjust()
        for changes in (dict(actor=51), dict(target=11), dict(delta=-5), dict(reason="另一原因"),
                        dict(when=NOW + timedelta(microseconds=1)), dict(expected_balance=9)):
            with self.subTest(changes=changes), self.assertRaises(AdjustmentConflict):
                self.adjust(**changes)
        self.assertEqual(self.store.balance(1, 10), 15)
        self.assertEqual(self.store.balance(1, 11), 0)
        self.assertEqual(self.count(), 1)

    def test_guild_request_and_target_scope(self):
        self.adjust()
        receipt = self.adjust(guild=2, expected_balance=0, delta=3)
        self.assertEqual((receipt.before, receipt.after), (0, 3))
        self.adjust(request_id=101, target=11, expected_balance=0, delta=2)
        self.assertEqual(self.store.balance(1, 10), 15)
        self.assertEqual(self.store.balance(2, 10), 3)
        self.assertEqual(self.store.balance(1, 11), 2)
        self.assertEqual(self.store.earned(1, 11), 0)

    def test_stale_preview_underflow_and_integer_limits_do_not_write(self):
        with self.assertRaises(StaleCoinPreview):
            self.adjust(expected_balance=9)
        with self.assertRaises(InsufficientCoins):
            self.adjust(delta=-11)
        with self.assertRaises(InsufficientCoins):
            self.adjust(delta=-MAX_COIN_VALUE - 1)
        with self.assertRaises(CoinBalanceOverflow):
            self.adjust(delta=MAX_COIN_VALUE)
        for delta in (0, True, 1.0, "5", None, MAX_COIN_VALUE + 1, -MAX_COIN_VALUE - 2):
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                self.adjust(delta=delta)
        for balance in (-1, True, 10.0):
            with self.subTest(balance=balance), self.assertRaises(ValueError):
                self.adjust(expected_balance=balance)
        self.assertEqual((self.count(), self.store.balance(1, 10)), (0, 10))

    def test_validates_reason_timestamp_and_snowflake_ids(self):
        for reason in ("", " \n\t", "x" * 501, None, 123):
            with self.subTest(reason=reason), self.assertRaises(ValueError):
                self.adjust(reason=reason)
        with self.assertRaises(ValueError):
            self.adjust(when=NOW.replace(tzinfo=None))
        for key in ("guild", "actor", "target", "request_id"):
            for value in (0, -1, True, "10", MAX_COIN_VALUE + 1):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    self.adjust(**{key: value})
        self.assertEqual(self.count(), 0)

    def test_simultaneous_same_request_commits_once_and_replays_after_reopen(self):
        def adjust(_):
            return CheckinStore(self.path).adjust_coins(1, 50, 10, 100, 5, "合成測試調整", NOW, 10)
        with ThreadPoolExecutor(max_workers=8) as pool:
            receipts = list(pool.map(adjust, range(8)))
        self.assertTrue(all(receipt == receipts[0] for receipt in receipts))
        self.assertEqual(self.store.balance(1, 10), 15)
        self.assertEqual(self.count(), 1)

    def test_simultaneous_different_requests_require_fresh_preview(self):
        def adjust(request_id):
            try:
                return CheckinStore(self.path).adjust_coins(1, 50, 10, request_id, -7, "移除", NOW, 10)
            except StaleCoinPreview:
                return None
        with ThreadPoolExecutor(max_workers=8) as pool:
            receipts = list(pool.map(adjust, range(100, 108)))
        self.assertEqual(sum(receipt is not None for receipt in receipts), 1)
        self.assertEqual((self.count(), self.store.balance(1, 10)), (1, 3))

    def test_failed_write_rolls_back_and_same_request_can_retry(self):
        with connect_sqlite(self.path) as db:
            db.execute("""CREATE TRIGGER reject_adjustment BEFORE INSERT ON club_coin_adjustments
                BEGIN SELECT RAISE(ABORT, 'synthetic storage failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.adjust()
        self.store = CheckinStore(self.path)
        self.assertEqual((self.count(), self.store.balance(1, 10)), (0, 10))
        with connect_sqlite(self.path) as db:
            db.execute("DROP TRIGGER reject_adjustment")
        self.assertEqual(self.adjust().after, 15)

    def test_shared_dice_checkin_and_blackjack_balances_and_stale_previews(self):
        self.adjust(delta=20)
        with patch("features.daily_checkin.secrets.randbelow", return_value=0):
            self.store.play_dice(1, 10, 200, "small", 5)
        with self.assertRaises(StaleCoinPreview):
            self.adjust(request_id=101, expected_balance=30)
        with patch("features.club_blackjack._new_deck", return_value=deck_with("10♠", "6♥", "7♦", "10♣", "10♦")):
            hand = BlackjackStore(self.store).begin(1, 10, 300, 7)
        self.assertEqual(hand.balance, 18)
        with self.assertRaises(InsufficientCoins):
            self.adjust(request_id=101, expected_balance=18, delta=-19)
        self.assertEqual(self.adjust(request_id=101, expected_balance=18, delta=-18).after, 0)
        self.assertTrue(self.store.claim(1, 10, 2, NOW + timedelta(days=1)))
        with self.assertRaises(StaleCoinPreview):
            self.adjust(request_id=102, expected_balance=0)
        receipt = BlackjackStore(self.store).act(1, 10, 300, 0, "stand")
        self.assertEqual((receipt.balance, self.store.balance(1, 10)), (24, 24))
        self.assertEqual(self.store.earned(1, 10), 20)

    def test_adjustment_vs_dice_race_cannot_spend_same_available_coins(self):
        def adjust():
            try:
                return self.adjust(delta=-7)
            except StaleCoinPreview:
                return None
        def dice():
            try:
                return self.store.play_dice(1, 10, 200, "small", 6)
            except InsufficientCoins:
                return None
        with patch("features.daily_checkin.secrets.randbelow", return_value=0):
            with ThreadPoolExecutor(max_workers=2) as pool:
                receipts = [future.result() for future in (pool.submit(adjust), pool.submit(dice))]
        self.assertEqual(sum(receipt is not None for receipt in receipts), 1)
        self.assertIn(self.store.balance(1, 10), (3, 4))

    def test_adjustment_vs_blackjack_race_cannot_spend_reserved_coins(self):
        blackjack = BlackjackStore(self.store)
        def adjust():
            try:
                return self.adjust(delta=-6)
            except StaleCoinPreview:
                return None
        def begin():
            try:
                return blackjack.begin(1, 10, 300, 7)
            except InsufficientCoins:
                return None
        with patch("features.club_blackjack._new_deck", return_value=deck_with("10♠", "6♥", "7♦", "10♣", "10♦")):
            with ThreadPoolExecutor(max_workers=2) as pool:
                receipts = [future.result() for future in (pool.submit(adjust), pool.submit(begin))]
        self.assertEqual(sum(receipt is not None for receipt in receipts), 1)
        self.assertIn(self.store.balance(1, 10), (3, 4))

    def test_adjustment_vs_checkin_race_keeps_credit_and_gross(self):
        def adjust():
            try:
                return self.adjust(delta=-7)
            except StaleCoinPreview:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            adjustment = pool.submit(adjust)
            credit = pool.submit(self.store.claim, 1, 10, 2, NOW + timedelta(days=1))
            receipt, credited = adjustment.result(), credit.result()
        self.assertTrue(credited)
        self.assertEqual(self.store.earned(1, 10), 20)
        self.assertEqual(self.store.balance(1, 10), 13 if receipt else 20)

    def test_positive_adjustment_must_cover_outstanding_blackjack_win(self):
        self.adjust(delta=MAX_COIN_VALUE - 20)
        blackjack = BlackjackStore(self.store)
        with patch("features.club_blackjack._new_deck", return_value=deck_with("10♠", "6♥", "7♦", "10♣", "10♦")):
            blackjack.begin(1, 10, 300, 5)
        available = MAX_COIN_VALUE - 15
        with self.assertRaises(CoinBalanceOverflow):
            self.adjust(request_id=101, expected_balance=available, delta=6)
        accepted = self.adjust(request_id=101, expected_balance=available, delta=5)
        self.assertEqual(accepted.after, MAX_COIN_VALUE - 10)
        self.assertEqual(blackjack.act(1, 10, 300, 0, "stand").balance, MAX_COIN_VALUE)
        self.assertEqual(self.store.balance(1, 10), MAX_COIN_VALUE)

    def test_large_offsetting_grants_dice_and_blackjack_never_overflow_wallet(self):
        # Every individual change and balance is valid. Lifetime positive admin
        # and negative game subtotals each exceed 64-bit after five rounds.
        amount = MAX_COIN_VALUE // 4
        blackjack = BlackjackStore(self.store)
        for index in range(10):
            self.assertEqual(self.store.balance(1, 10), 10)
            self.adjust(request_id=100 + index, delta=amount)
            if index % 2:
                with patch("features.club_blackjack._new_deck", return_value=deck_with("10♠", "10♥", "7♦", "9♣")):
                    hand = blackjack.begin(1, 10, 300 + index, amount)
                self.assertEqual(hand.balance, 10)
                self.assertEqual(blackjack.act(1, 10, 300 + index, 0, "stand").status, "loss")
            else:
                with patch("features.daily_checkin.secrets.randbelow", return_value=0):
                    self.store.play_dice(1, 10, 200 + index, "small", amount)
            self.assertEqual(self.store.balance(1, 10), 10)
        self.store = CheckinStore(self.path)
        self.assertIs(type(self.store.balance(1, 10)), int)
        self.assertEqual(self.store.balance(1, 10), 10)
        self.assertEqual(self.adjust(request_id=111, delta=-1).after, 9)
        self.assertEqual(self.adjust(request_id=112, delta=1, expected_balance=9).after, 10)
        self.assertEqual(self.store.earned(1, 10), 10)
        with connect_sqlite(self.path) as db:
            with self.assertRaisesRegex(sqlite3.OperationalError, "integer overflow"):
                db.execute("SELECT SUM(delta) FROM club_coin_adjustments").fetchone()

    def test_normal_balance_does_not_register_fallback_aggregate(self):
        self.adjust()
        with connect_sqlite(self.path) as db:
            # A proxy leaves all SQL real but rejects any aggregate registration.
            class NativeOnly:
                execute = db.execute
                def create_aggregate(self, *args):
                    raise AssertionError("ordinary reads should use native SUM")
            self.assertEqual(self.store._balance(NativeOnly(), 1, 10), 15)

    def test_preview_checks_actual_delta_and_never_writes(self):
        self.assertEqual(self.store.preview_adjustment(1, 10, 5), 10)
        self.assertEqual(self.store.preview_adjustment(1, 10, -10), 10)
        with self.assertRaises(InsufficientCoins):
            self.store.preview_adjustment(1, 10, -11)
        with self.assertRaises(CoinBalanceOverflow):
            self.store.preview_adjustment(1, 10, MAX_COIN_VALUE)
        for delta in (0, True, 1.0, MAX_COIN_VALUE + 1):
            with self.assertRaises(ValueError):
                self.store.preview_adjustment(1, 10, delta)
        with self.assertRaises(ValueError):
            self.store.preview_adjustment(1, 0, 5)
        self.assertEqual((self.count(), self.store.balance(1, 10)), (0, 10))
        blackjack = BlackjackStore(self.store)
        with patch("features.club_blackjack._new_deck", return_value=deck_with("10♠", "6♥", "7♦", "10♣", "10♦")):
            blackjack.begin(1, 10, 300, 7)
        with self.assertRaises(InsufficientCoins):
            self.store.preview_adjustment(1, 10, -4)
        with self.assertRaises(CoinBalanceOverflow):
            self.store.preview_adjustment(1, 10, MAX_COIN_VALUE - 16)
        self.assertEqual(self.store.preview_adjustment(1, 10, -3), 3)
        self.assertEqual(self.count(), 0)

    def test_remedial_removal_from_above_max_checkin_balance_and_exact_before_audit(self):
        self.adjust(delta=MAX_COIN_VALUE - 10)
        self.assertTrue(self.store.claim(1, 10, 2, NOW + timedelta(days=1)))
        above_max = MAX_COIN_VALUE + 10
        self.assertEqual(self.store.balance(1, 10), above_max)
        self.assertEqual(self.store.preview_adjustment(1, 10, -10), above_max)
        with self.assertRaises(CoinBalanceOverflow):
            self.store.preview_adjustment(1, 10, -9)
        receipt = self.adjust(request_id=101, delta=-10, expected_balance=above_max)
        self.assertEqual((receipt.before, receipt.after), (above_max, MAX_COIN_VALUE))
        self.store = CheckinStore(self.path)
        self.assertEqual(self.adjust(request_id=101, delta=-10, expected_balance=above_max), receipt)
        self.assertEqual(self.store.balance(1, 10), MAX_COIN_VALUE)
        self.assertEqual(self.store.earned(1, 10), 20)
        with connect_sqlite(self.path) as db:
            self.assertEqual(db.execute("""SELECT balance_before,typeof(balance_before)
                FROM club_coin_adjustments WHERE request_id=101""").fetchone(), (str(above_max), "text"))


if __name__ == "__main__":
    unittest.main()
