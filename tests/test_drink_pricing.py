from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from core.sqlite_storage import connect_sqlite
from features.club_blackjack import BlackjackStore
from features.club_duels import DuelStore
from features.daily_checkin import (
    MAX_COIN_VALUE, AdjustmentConflict, CheckinStore, CoinBalanceOverflow,
    InsufficientCoins, StaleCoinPreview, local_day,
)
from features.drink_pricing import finish_drink, reserve_drink


NOW = datetime(2026, 12, 2, 15, 59, 59, tzinfo=timezone.utc)
NEXT = NOW + timedelta(seconds=1)
DAY = local_day(NOW)


class DrinkPricingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "wallet.sqlite3"
        self.store = CheckinStore(self.path)

    def reserve(self, request, *, when=NOW, paid_day=None):
        return reserve_drink(self.store, 1, 10, request, when, paid_day=paid_day)

    def finish(self, request, delivered=True, when=NOW):
        return finish_drink(self.store, 1, 10, request, when, delivered=delivered, bot_id=99)

    def first(self):
        self.assertEqual(self.reserve(1), "free")
        self.assertTrue(self.finish(1))

    def test_no_wallet_needed_failed_first_frees_slot_but_never_replays(self):
        self.assertEqual(self.reserve(1, paid_day=DAY), "expired")
        self.assertEqual(self.reserve(1), "free")
        self.assertEqual(self.reserve(2), "busy")
        self.assertFalse(finish_drink(self.store, 1, 11, 1, NOW, delivered=True, bot_id=99))
        self.assertTrue(self.finish(1, False))
        self.assertFalse(self.finish(1))
        self.assertEqual(self.reserve(1), "duplicate")
        self.assertEqual(self.reserve(2), "free")
        self.assertTrue(self.finish(2))
        self.assertEqual(self.reserve(3), "insufficient")
        self.assertEqual(self.store.balance(1, 10), 0)
        self.assertEqual(reserve_drink(self.store, 2, 10, 1, NOW), "free")
        self.assertEqual(reserve_drink(self.store, 1, 11, 4, NOW), "free")
        self.assertEqual(reserve_drink(self.store, 1, 11, 2, NOW), "duplicate")

    def test_quote_no_debit_failed_payment_restart_and_success_receipt(self):
        self.store.claim(1, 10, 501, NOW)
        self.first()
        self.assertEqual(self.reserve(2), "confirm")
        self.assertEqual(self.store.balance(1, 10), 10)
        self.assertFalse(self.finish(2))
        self.assertEqual(self.reserve(2, paid_day=DAY), "paid")
        self.store = CheckinStore(self.path)
        self.assertEqual(self.store.balance(1, 10), 5)
        self.assertEqual(self.reserve(2, paid_day=DAY), "duplicate")
        self.assertEqual(self.reserve(3), "busy")
        self.assertTrue(self.finish(2, False))
        self.assertEqual(self.store.balance(1, 10), 10)
        self.assertEqual(self.reserve(2, paid_day=DAY), "duplicate")
        self.assertEqual(self.reserve(3, paid_day=DAY), "paid")
        self.assertTrue(self.finish(3))
        self.assertFalse(self.finish(3, False))
        self.store = CheckinStore(self.path)
        self.assertEqual(self.reserve(3, when=NEXT), "duplicate")
        self.assertEqual(self.store.balance(1, 10), 5)
        self.assertEqual(self.store.earned(1, 10), 10)
        with connect_sqlite(self.path) as db:
            self.assertEqual(db.execute("""SELECT guild,request_id,actor,target,delta,reason,
                balance_before,balance_after FROM club_coin_adjustments""").fetchall(),
                [(1, 3, 99, 10, -5, "self-drink", "10", 5)])

    def test_midnight_stale_quote_and_unresolved_yesterday_keeps_hold_only(self):
        self.store.claim(1, 10, 501, NOW)
        self.first()
        self.assertEqual(self.reserve(2), "confirm")
        self.assertEqual(self.reserve(3, paid_day=DAY), "paid")
        self.store = CheckinStore(self.path)
        self.assertEqual(self.reserve(2, when=NEXT, paid_day=DAY), "expired")
        self.assertEqual(self.reserve(4, when=NEXT), "free")
        self.assertTrue(self.finish(4, when=NEXT))
        self.assertEqual(self.reserve(2, when=NEXT, paid_day=DAY), "expired")
        self.assertEqual(self.reserve(5, when=NEXT, paid_day=local_day(NEXT)), "paid")
        self.assertEqual(self.store.balance(1, 10), 0)
        self.assertTrue(self.finish(3, False, NEXT))
        self.assertTrue(self.finish(5, when=NEXT))
        self.assertEqual(self.store.balance(1, 10), 5)

    def test_concurrent_same_request_and_distinct_firsts(self):
        self.store.claim(1, 10, 501, NOW)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(self.reserve, range(1, 9)))
            self.assertCountEqual(results, ["free"] + ["busy"] * 7)
            self.assertTrue(self.finish(1 + results.index("free")))
            results = list(pool.map(lambda _: self.reserve(20, paid_day=DAY), range(8)))
            self.assertCountEqual(results, ["paid"] + ["duplicate"] * 7)
            self.assertEqual(sum(pool.map(self.finish, [20] * 8)), 1)
        self.assertEqual(self.store.balance(1, 10), 5)

    def test_only_one_of_dice_and_purchase_can_take_last_coins(self):
        self.first()
        self.store.adjust_coins(1, 88, 10, 99, 5, "seed", NOW, 0)
        self.assertEqual(self.reserve(2), "confirm")
        barrier = Barrier(2)

        def purchase():
            barrier.wait()
            return self.reserve(2, paid_day=DAY)

        def play():
            barrier.wait()
            try:
                self.store.play_dice(1, 10, 500, "big", 5)
            except InsufficientCoins:
                return "insufficient"
            return "played"

        with patch("features.daily_checkin.secrets.randbelow", return_value=0), ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(purchase), pool.submit(play)]
            results = [future.result() for future in futures]
        self.assertIn(results, [["paid", "insufficient"], ["insufficient", "played"]])
        self.assertEqual(self.finish(2), results[0] == "paid")
        self.assertEqual(self.store.balance(1, 10), 0)

    def test_hold_shared_with_adjustment_duel_blackjack_and_checkin(self):
        self.first()
        self.store.claim(1, 10, 501, NOW)
        self.store.claim(1, 11, 502, NOW)
        duel = DuelStore(self.store)
        duel.invite(1, 10, 11, 900, 10, 77, NOW.timestamp())
        self.assertEqual(self.reserve(2, paid_day=DAY), "paid")
        with self.assertRaises(InsufficientCoins):
            duel.respond(1, 11, 900, True, NOW.timestamp())
        with self.assertRaises(InsufficientCoins):
            BlackjackStore(self.store).begin(1, 10, 502, 6)
        with self.assertRaises(StaleCoinPreview):
            self.store.adjust_coins(1, 88, 10, 89, -10, "old preview", NOW, 10)
        self.assertTrue(self.store.claim(1, 10, 503, NEXT))
        self.assertEqual(self.store.balance(1, 10), 15)
        self.assertTrue(self.finish(2, when=NEXT))
        self.assertEqual(self.store.balance(1, 10), 15)

    def test_atomic_failure_and_conflicting_adjustment_ids(self):
        self.first()
        self.store.adjust_coins(1, 88, 10, 99, 5, "seed", NOW, 0)
        self.assertEqual(self.reserve(99, paid_day=DAY), "duplicate")
        self.assertEqual(self.reserve(2, paid_day=DAY), "paid")
        with self.assertRaises(AdjustmentConflict):
            self.store.adjust_coins(1, 88, 10, 2, 5, "collision", NOW, 0)
        with self.assertRaises(ValueError):
            finish_drink(self.store, 1, 10, 2, NOW, delivered=True, bot_id=0)
        self.assertEqual(self.store.balance(1, 10), 0)
        self.assertEqual(self.reserve(2, paid_day=DAY), "duplicate")
        self.assertTrue(self.finish(2, False))
        self.assertEqual(self.store.balance(1, 10), 5)

    def test_open_hand_and_pending_refund_are_both_protected(self):
        self.first()
        self.store.adjust_coins(1, 88, 10, 99, MAX_COIN_VALUE - 12, "seed", NOW, 0)
        with patch("features.club_blackjack._new_deck", return_value=["10♠", "10♥", "9♦", "8♣"]):
            blackjack = BlackjackStore(self.store)
            self.assertEqual(blackjack.begin(1, 10, 90, 5).status, "open")
        self.assertEqual(self.reserve(2, paid_day=DAY), "paid")
        with self.assertRaises(CoinBalanceOverflow):
            self.store.claim(1, 10, 501, NOW)
        self.assertIsNone(self.store.receipt(1, 10, NOW))
        self.assertEqual(blackjack.act(1, 10, 90, 0, "stand").status, "win")
        self.assertTrue(self.finish(2, False))
        self.assertEqual(self.store.balance(1, 10), MAX_COIN_VALUE - 7)

    def test_exact_sum_fallback_and_refund_ceiling_for_all_wallet_entries(self):
        self.first()
        maximum = MAX_COIN_VALUE
        self.store.adjust_coins(1, 88, 10, 100, maximum - 10, "seed", NOW, 0)
        with patch("features.daily_checkin.secrets.randbelow", return_value=0):
            self.store.play_dice(1, 10, 500, "big", 10)
        self.store.adjust_coins(1, 88, 10, 101, 20, "grant", NOW, maximum - 20)
        self.assertEqual(self.reserve(2, paid_day=DAY), "paid")
        self.assertEqual(self.store.balance(1, 10), maximum - 5)
        with self.assertRaises(CoinBalanceOverflow):
            self.store.preview_adjustment(1, 10, 1)
        with self.assertRaises(CoinBalanceOverflow):
            self.store.play_dice(1, 10, 501, "big", 1)
        with self.assertRaises(CoinBalanceOverflow):
            BlackjackStore(self.store).begin(1, 10, 502, 1)
        with self.assertRaises(CoinBalanceOverflow):
            DuelStore(self.store).invite(1, 10, 11, 503, 1, 77, NOW.timestamp())
        self.assertTrue(self.finish(2, False))
        self.assertEqual(self.store.balance(1, 10), maximum)
