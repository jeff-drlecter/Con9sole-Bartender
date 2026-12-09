from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from core.sqlite_storage import connect_sqlite
from features.club_blackjack import BlackjackStore, _new_deck, hand_total
from features.daily_checkin import CheckinStore, CoinBalanceOverflow, InsufficientCoins, MAX_COIN_VALUE


NOW = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
DECK = "features.club_blackjack._new_deck"
OPEN = ("10♠", "6♥", "7♦", "10♣", "10♦")


def deck_with(*first):
    deck = [rank + suit for suit in "♠♥♦♣"
            for rank in ("A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K")]
    assert len(set(first)) == len(first) and set(first) <= set(deck)
    return list(first) + [card for card in deck if card not in first]


class BlackjackTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "coins.sqlite3"
        self.wallet = CheckinStore(self.path)
        self.store = BlackjackStore(self.path)
        self.credit()

    def credit(self, guild=1, user=10, interaction=1, when=NOW):
        self.assertTrue(self.wallet.claim(guild, user, interaction, when))

    def begin(self, cards=OPEN, stake=5, round_id=100):
        with patch(DECK, return_value=deck_with(*cards)):
            return self.store.begin(1, 10, round_id, stake)

    def test_standard_unique_secure_shuffled_deck(self):
        with patch("features.club_blackjack.secrets.SystemRandom") as random:
            random.return_value.shuffle.side_effect = lambda cards: cards.reverse()
            deck = _new_deck()
        random.return_value.shuffle.assert_called_once()
        self.assertEqual((len(deck), len(set(deck))), (52, 52))
        self.assertEqual(deck[0], "K♣")
        self.assertEqual(sum(card.startswith("A") for card in deck), 4)

    def test_reuses_initialized_wallet_and_settlement_discards_shoe(self):
        with patch("features.club_blackjack.CheckinStore.__init__", side_effect=AssertionError("duplicate init")):
            store = BlackjackStore(self.wallet)
        hand = self.begin()
        with connect_sqlite(self.path) as db:
            self.assertNotEqual(db.execute("SELECT deck FROM club_coin_blackjack").fetchone()[0], "[]")
        receipt = store.act(1, 10, hand.round_id, 0, "stand")
        with connect_sqlite(self.path) as db:
            self.assertEqual(db.execute("SELECT deck FROM club_coin_blackjack").fetchone()[0], "[]")
        self.assertEqual(store.get(1, 10, 100), receipt)

    def test_aces_soft_and_hard_totals(self):
        for cards, expected in [(("A♠", "6♥"), (17, True)),
                                (("A♠", "A♥", "9♦"), (21, True)),
                                (("A♠", "A♥", "K♦"), (12, False)),
                                (("A♠", "9♥", "8♦"), (18, False)),
                                (("K♠", "Q♥", "2♦"), (22, False))]:
            with self.subTest(cards=cards):
                self.assertEqual(hand_total(cards), expected)

    def test_reserve_hidden_dealer_and_restart_without_redraw(self):
        hand = self.begin(stake=7)
        self.assertEqual((hand.status, hand.revision, hand.balance, hand.delta), ("open", 0, 3, 0))
        self.assertEqual(hand.player, ("10♠", "7♦"))
        self.assertEqual((hand.dealer, hand.dealer_total, hand.dealer_hidden), (("6♥",), 6, True))
        self.assertFalse(hand.dealer_natural)
        self.assertNotIn("deck", asdict(hand))
        self.assertNotIn("10♣", str(asdict(hand)))
        self.assertEqual(CheckinStore(self.path).balance(1, 10), 3)
        self.assertEqual(self.wallet.earned(1, 10), 10)
        self.store = BlackjackStore(self.path)
        with patch(DECK, side_effect=AssertionError("must resume")):
            self.assertEqual(self.store.active(1, 10), hand)
            self.assertEqual(self.store.get(1, 10, 100), hand)
            self.assertEqual(self.store.begin(1, 10, 100, 1), hand)
            self.assertEqual(self.store.begin(1, 10, 101, 0), hand)

    def test_win_loss_push_and_dealer_soft17_stand(self):
        scenarios = [
            (OPEN, "win", 15, 3),
            (("10♠", "10♥", "7♦", "9♣"), "loss", 5, 2),
            (("10♠", "10♥", "8♦", "8♣"), "push", 10, 2),
            (("10♠", "A♥", "8♦", "6♣", "4♠"), "win", 15, 2),
            (("10♠", "10♥", "8♦", "7♣", "4♠"), "win", 15, 2),
        ]
        for index, (cards, status, balance, dealer_count) in enumerate(scenarios):
            with self.subTest(status=status, cards=cards):
                if index:
                    self.setUp()
                hand = self.begin(cards)
                settled = self.store.act(1, 10, hand.round_id, hand.revision, "stand")
                self.assertEqual((settled.status, settled.balance), (status, balance))
                self.assertEqual(settled.delta, balance - 10)
                self.assertEqual(len(settled.dealer), dealer_count)
                self.assertFalse(settled.dealer_hidden)
                self.assertEqual(self.wallet.balance(1, 10), balance)
                self.assertIsNone(self.store.active(1, 10))

    def test_naturals_even_money_beats_ordinary_and_both_push(self):
        for index, (cards, status, balance) in enumerate([
            (("A♠", "9♥", "K♦", "8♣"), "win", 15),
            (("A♠", "A♥", "K♦", "Q♣"), "push", 10),
            (("10♠", "A♥", "9♦", "K♣"), "loss", 5),
        ]):
            with self.subTest(cards=cards):
                if index:
                    self.setUp()
                hand = self.begin(cards)
                self.assertEqual((hand.status, hand.balance, hand.revision), (status, balance, 0))
                self.assertFalse(hand.dealer_hidden)
                self.assertEqual(self.store.act(1, 10, 100, 0, "hit"), hand)
                self.assertEqual(self.wallet.balance(1, 10), balance)

    def test_hit21_auto_stands_and_bust_does_not_draw_dealer(self):
        hand = self.begin(("5♠", "10♥", "6♦", "7♣", "10♦"))
        settled = self.store.act(1, 10, 100, 0, "hit")
        self.assertEqual((settled.player_total, settled.status, settled.revision), (21, "win", 1))
        self.assertFalse(settled.player_natural)
        self.assertEqual(len(settled.dealer), 2)
        self.assertEqual(self.store.act(1, 10, 100, 1, "hit"), settled)
        with patch(DECK, return_value=deck_with("10♠", "6♥", "9♦", "10♣", "5♦")):
            second = self.store.begin(1, 10, 101, 5)
        bust = self.store.act(1, 10, 101, second.revision, "hit")
        self.assertEqual((bust.player_total, bust.status, len(bust.dealer)), (24, "loss", 2))

    def test_dealer_drawing_converts_soft_ace_then_stands_at_hard17(self):
        self.begin(("K♠", "A♥", "Q♦", "2♣", "9♦", "5♣"))
        receipt = self.store.act(1, 10, 100, 0, "stand")
        self.assertEqual((receipt.dealer_total, receipt.dealer_soft, len(receipt.dealer)), (17, False, 4))
        self.assertEqual(receipt.status, "win")

    def test_duplicate_opening_aliases_do_not_rebet_after_settlement(self):
        hand = self.begin()
        self.assertEqual(self.store.begin(1, 10, 101, 9), hand)
        receipt = self.store.act(1, 10, 100, 0, "stand")
        self.store = BlackjackStore(self.path)
        with patch(DECK, side_effect=AssertionError("old opening must not redeal")):
            self.assertEqual(self.store.begin(1, 10, 100, 0), receipt)
            self.assertEqual(self.store.begin(1, 10, 101, 100), receipt)
        self.assertEqual(self.wallet.balance(1, 10), 15)
        with patch(DECK, return_value=deck_with(*OPEN)):
            self.assertEqual(self.store.begin(1, 10, 102, 1).round_id, 102)

    def test_revision_retries_and_simultaneous_hits_only_draw_once(self):
        self.begin(("2♠", "10♥", "3♦", "6♣", "4♦", "K♣"))
        with ThreadPoolExecutor(max_workers=8) as pool:
            hands = list(pool.map(lambda _: BlackjackStore(self.path).act(1, 10, 100, 0, "hit"), range(8)))
        self.assertTrue(all(hand == hands[0] for hand in hands))
        self.assertEqual((hands[0].revision, hands[0].player_total, len(hands[0].player)), (1, 9, 3))
        self.assertEqual(self.store.act(1, 10, 100, 0, "stand"), hands[0])
        with ThreadPoolExecutor(max_workers=8) as pool:
            receipts = list(pool.map(lambda _: BlackjackStore(self.path).act(1, 10, 100, 1, "stand"), range(8)))
        self.assertTrue(all(hand == receipts[0] for hand in receipts))
        self.assertEqual((receipts[0].revision, receipts[0].balance), (2, 15))

    def test_parallel_begins_only_one_open_and_aliases_every_opening(self):
        with patch(DECK, side_effect=lambda: deck_with(*OPEN)) as decks:
            with ThreadPoolExecutor(max_workers=8) as pool:
                hands = list(pool.map(lambda opening: BlackjackStore(self.path).begin(1, 10, opening, 7),
                                      range(100, 108)))
        self.assertTrue(all(hand == hands[0] for hand in hands))
        self.assertEqual(decks.call_count, 1)
        self.assertEqual(self.wallet.balance(1, 10), 3)
        receipt = self.store.act(1, 10, hands[0].round_id, 0, "stand")
        for opening in range(100, 108):
            self.assertEqual(self.store.begin(1, 10, opening, 7), receipt)

    def test_isolation_and_invalid_inputs_fail_without_deal(self):
        with patch(DECK, side_effect=AssertionError("must not deal")):
            for stake in (0, -1, True, 1.5, "5", MAX_COIN_VALUE + 1):
                with self.assertRaises(ValueError):
                    self.store.begin(1, 10, 100, stake)
            with self.assertRaises(InsufficientCoins):
                self.store.begin(1, 10, 100, 11)
        hand = self.begin()
        for guild, user in ((2, 10), (1, 11)):
            self.assertIsNone(self.store.get(guild, user, 100))
            self.assertIsNone(self.store.active(guild, user))
            with self.assertRaises(KeyError):
                self.store.act(guild, user, 100, 0, "stand")
            self.credit(guild, user, 2)
            with patch(DECK, return_value=deck_with(*OPEN)):
                other = self.store.begin(guild, user, 100, 1)
            self.assertEqual(other.balance, 9)
        with self.assertRaises(ValueError):
            self.store.act(1, 10, 100, 0, "double")
        self.assertEqual(self.store.get(1, 10, 100), hand)

    def test_reserved_funds_shared_with_dice_and_future_checkin(self):
        self.begin(stake=7)
        with patch("features.daily_checkin.secrets.randbelow", side_effect=AssertionError("no funds")):
            with self.assertRaises(InsufficientCoins):
                self.wallet.play_dice(1, 10, 200, "small", 4)
        with patch("features.daily_checkin.secrets.randbelow", return_value=0):
            self.assertEqual(self.wallet.play_dice(1, 10, 200, "small", 3).balance, 0)
        self.credit(interaction=2, when=NOW + timedelta(days=1))
        self.assertEqual(self.store.active(1, 10).balance, 10)
        receipt = self.store.act(1, 10, 100, 0, "stand")
        self.assertEqual((receipt.balance, receipt.delta), (24, 7))
        self.assertEqual(self.wallet.balance(1, 10), 24)
        self.assertEqual(self.wallet.earned(1, 10), 20)

    def test_dice_and_blackjack_cannot_reserve_same_coins(self):
        def begin():
            try:
                return self.store.begin(1, 10, 100, 7)
            except InsufficientCoins:
                return None
        def dice():
            try:
                return self.wallet.play_dice(1, 10, 200, "small", 6)
            except InsufficientCoins:
                return None
        with patch(DECK, side_effect=lambda: deck_with(*OPEN)), \
                patch("features.daily_checkin.secrets.randbelow", return_value=0):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = [future.result() for future in (pool.submit(begin), pool.submit(dice))]
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertIn(self.wallet.balance(1, 10), (3, 4))

    def test_checkin_and_begin_race_retains_credit_and_reservation(self):
        with patch(DECK, side_effect=lambda: deck_with(*OPEN)):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(self.store.begin, 1, 10, 100, 10),
                           pool.submit(self.wallet.claim, 1, 10, 2, NOW + timedelta(days=1))]
                [future.result() for future in futures]
        self.assertEqual(self.wallet.balance(1, 10), 10)
        self.assertEqual(self.wallet.earned(1, 10), 20)
        self.assertEqual(self.store.act(1, 10, 100, 0, "stand").balance, 30)

    def test_failed_begin_and_action_rollback_all_cards_reservations_and_aliases(self):
        with patch(DECK, side_effect=OSError("entropy unavailable")):
            with self.assertRaises(OSError):
                self.store.begin(1, 10, 100, 5)
        self.assertEqual(self.wallet.balance(1, 10), 10)
        self.assertIsNone(self.store.active(1, 10))
        hand = self.begin()
        with connect_sqlite(self.path) as db:
            db.execute("""CREATE TRIGGER reject_bj BEFORE UPDATE ON club_coin_blackjack
                BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.act(1, 10, 100, 0, "stand")
        self.assertEqual(BlackjackStore(self.path).get(1, 10, 100), hand)
        self.assertEqual(self.wallet.balance(1, 10), 5)
        with connect_sqlite(self.path) as db:
            db.execute("DROP TRIGGER reject_bj")
        self.assertEqual(self.store.act(1, 10, 100, 0, "stand").balance, 15)

    def test_failed_opening_receipt_write_rolls_back_new_hand_and_reservation(self):
        with connect_sqlite(self.path) as db:
            db.execute("""CREATE TRIGGER reject_opening BEFORE INSERT ON club_blackjack_openings
                BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
        with patch(DECK, return_value=deck_with(*OPEN)):
            with self.assertRaises(sqlite3.IntegrityError):
                self.store.begin(1, 10, 100, 7)
        self.assertIsNone(BlackjackStore(self.path).get(1, 10, 100))
        self.assertEqual(self.wallet.balance(1, 10), 10)
        with connect_sqlite(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM club_blackjack_openings").fetchone()[0], 0)
            db.execute("DROP TRIGGER reject_opening")
        self.assertEqual(self.begin(stake=7).balance, 3)

    def test_integer_limit_accounts_for_reserved_win_liability(self):
        delta = MAX_COIN_VALUE - 20
        with connect_sqlite(self.path) as db:
            db.execute("""INSERT INTO club_coin_dice
                (guild,user,round_id,side,die1,die2,die3,stake,delta,balance)
                VALUES(1,10,99,'big',4,5,6,?,?,?)""", (delta, delta, 10 + delta))
        with patch(DECK, side_effect=AssertionError("overflow must not deal")):
            with self.assertRaises(CoinBalanceOverflow):
                self.store.begin(1, 10, 100, 11)
        hand = self.begin(stake=5)
        self.assertEqual(hand.balance, MAX_COIN_VALUE - 15)
        with patch("features.daily_checkin.secrets.randbelow", side_effect=AssertionError("overflow")):
            with self.assertRaises(CoinBalanceOverflow):
                self.wallet.play_dice(1, 10, 200, "triple", 1)
        with self.assertRaises(CoinBalanceOverflow):
            self.wallet.claim(1, 10, 2, NOW + timedelta(days=1))
        self.assertEqual(self.wallet.earned(1, 10), 10)
        self.assertIsNone(self.wallet.receipt(1, 10, NOW + timedelta(days=1)))
        with patch("features.daily_checkin.secrets.randbelow", side_effect=[3, 4, 5]):
            self.assertEqual(self.wallet.play_dice(1, 10, 200, "big", 5).balance, MAX_COIN_VALUE - 10)
        receipt = self.store.act(1, 10, 100, 0, "stand")
        self.assertEqual(receipt.balance, MAX_COIN_VALUE)
        self.assertEqual(CheckinStore(self.path).balance(1, 10), MAX_COIN_VALUE)
        self.assertEqual(self.store.begin(1, 10, 100, 5), receipt)


if __name__ == "__main__":
    unittest.main()
