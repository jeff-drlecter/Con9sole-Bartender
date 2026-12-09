from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from itertools import product
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import call, patch

from core.sqlite_storage import connect_sqlite
from features.club_blackjack import BlackjackStore
from features.club_duels import (
    DuelError, DuelStore, DUEL_COOLDOWN_SECONDS, DUEL_TTL_SECONDS, MAX_INCOMING_DUELS,
)
from features.daily_checkin import (
    CheckinStore, CoinBalanceOverflow, InsufficientCoins, MAX_COIN_VALUE, StaleCoinPreview,
)

NOW = 1900000000.0
WHEN = datetime.fromtimestamp(NOW, timezone.utc)
ROLL = "features.club_duels._roll_d6"


def deck():
    first = ["10♠", "6♥", "7♦", "10♣", "10♦"]
    return first + [rank + suit for suit in "♠♥♦♣"
                    for rank in ("A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K")
                    if rank + suit not in first]


class DuelStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "coins.sqlite3"
        self.wallet = CheckinStore(self.path)
        self.store = DuelStore(self.wallet)
        self.credit(10)
        self.credit(11)

    def credit(self, user, guild=1, when=WHEN, interaction=None):
        self.assertTrue(self.wallet.claim(guild, user, interaction or user, when))

    def invite(self, **changes):
        data = dict(guild=1, challenger=10, opponent=11, round_id=100, stake=5, origin=101, now=NOW)
        data.update(changes)
        return self.store.invite(**data)

    def adjust(self, target, delta, request=500):
        return self.wallet.adjust_coins(1, 50, target, request, delta, "合成測試", WHEN,
                                        self.wallet.balance(1, target))

    def test_invitation_and_terminal_receipts_never_expose_or_move_balances(self):
        invite = self.invite()
        self.assertEqual((invite.status, invite.created_at, invite.expires_at),
                         ("pending", NOW, NOW + DUEL_TTL_SECONDS))
        self.assertEqual((invite.challenger_roll, invite.opponent_roll), (None, None))
        self.assertNotIn("balance", asdict(invite))
        self.assertEqual((self.wallet.balance(1, 10), self.wallet.balance(1, 11)), (10, 10))
        with patch(ROLL, side_effect=AssertionError("decline must not roll")):
            declined = self.store.respond(1, 11, 100, False, NOW + 1)
            self.assertEqual(declined.status, "declined")
            self.assertEqual(self.store.respond(1, 11, 100, True, NOW + 2), declined)
        self.assertEqual((self.wallet.balance(1, 10), self.wallet.balance(1, 11)), (10, 10))

    def test_all_36_independent_secure_roll_pairs_transfer_exact_stake_or_tie(self):
        for guild, (challenger, opponent) in enumerate(product(range(1, 7), repeat=2), start=2):
            with self.subTest(challenger=challenger, opponent=opponent):
                self.credit(10, guild)
                self.credit(11, guild)
                self.invite(guild=guild, stake=3)
                with patch("features.club_duels.secrets.randbelow", side_effect=[challenger-1, opponent-1]) as rng:
                    result = self.store.respond(guild, 11, 100, True, NOW)
                self.assertEqual(rng.call_args_list, [call(6), call(6)])
                delta = 3 if challenger > opponent else -3 if challenger < opponent else 0
                self.assertEqual((result.status, result.challenger_roll, result.opponent_roll),
                                 ("settled", challenger, opponent))
                self.assertEqual((self.wallet.balance(guild, 10), self.wallet.balance(guild, 11)),
                                 (10 + delta, 10 - delta))
                self.assertEqual((self.wallet.earned(guild, 10), self.wallet.earned(guild, 11)), (10, 10))

    def test_replay_restart_and_changed_accept_do_not_roll_or_transfer_twice(self):
        original = self.invite()
        self.assertEqual(self.invite(now=NOW + 1), original)
        with patch(ROLL, side_effect=[6, 1]):
            result = self.store.respond(1, 11, 100, True, NOW + 2)
        self.store = DuelStore(CheckinStore(self.path))
        with patch(ROLL, side_effect=AssertionError("settled retry must not roll")):
            self.assertEqual(self.store.respond(1, 11, 100, True, NOW + 10), result)
            self.assertEqual(self.store.respond(1, 11, 100, False, NOW + 10), result)
            self.assertEqual(self.invite(now=NOW + 200), result)
        self.assertEqual((self.wallet.balance(1, 10), self.wallet.balance(1, 11)), (15, 5))

    def test_no_self_spoof_or_cross_guild_and_immutable_opening_data(self):
        with self.assertRaises(DuelError):
            self.invite(opponent=10)
        self.invite()
        for changes in (dict(challenger=12), dict(opponent=12), dict(stake=4), dict(origin=102)):
            with self.subTest(changes=changes), self.assertRaises(DuelError):
                self.invite(**changes)
        with patch(ROLL, side_effect=AssertionError("unauthorized must not roll")):
            for guild, actor in ((1, 10), (1, 12), (2, 11)):
                with self.assertRaises(DuelError):
                    self.store.respond(guild, actor, 100, True, NOW)
        self.assertIsNone(self.store.get(2, 100))
        self.assertEqual(self.store.get(1, 100).status, "pending")
        for stake in (0, -1, True, 1.5, "5", MAX_COIN_VALUE + 1):
            with self.assertRaises(DuelError):
                self.invite(round_id=101, stake=stake)
        for now in (-1, True, float("nan"), float("inf"), 10 ** 1000):
            with self.assertRaises(DuelError):
                self.invite(round_id=101, now=now)
        with self.assertRaises(DuelError):
            self.store.respond(1, 11, 100, 1, NOW)

    def test_exact_expiry_boundary_is_zero_and_cannot_accept_or_claim(self):
        self.invite()
        self.assertEqual(len(self.store.incoming(1, 11, NOW + DUEL_TTL_SECONDS - .001)), 1)
        with patch(ROLL, side_effect=AssertionError("expiry must not roll")):
            result = self.store.respond(1, 11, 100, True, NOW + DUEL_TTL_SECONDS)
        self.assertEqual(result.status, "expired")
        self.assertEqual(self.store.incoming(1, 11, NOW + DUEL_TTL_SECONDS), [])
        self.assertFalse(self.store.claim_invite_once(1, 100, NOW + DUEL_TTL_SECONDS))
        self.assertFalse(self.store.claim_once(1, 100))
        self.assertEqual((self.wallet.balance(1, 10), self.wallet.balance(1, 11)), (10, 10))

    def test_one_pending_outgoing_cooldown_after_decline_and_opponent_inbox_limit(self):
        self.credit(12)
        self.invite()
        with self.assertRaisesRegex(DuelError, "等待回應"):
            self.invite(round_id=101, opponent=12, now=NOW + 60)
        self.store.respond(1, 11, 100, False, NOW + 60)
        with self.assertRaisesRegex(DuelError, "30 秒"):
            self.invite(round_id=101, now=NOW + 60 + DUEL_COOLDOWN_SECONDS - .001)
        self.invite(round_id=101, now=NOW + 60 + DUEL_COOLDOWN_SECONDS)
        for user in (12, 13):
            if user == 13:
                self.credit(user)
            self.invite(challenger=user, round_id=100 + user, now=NOW + 90)
        self.assertEqual(len(self.store.incoming(1, 11, NOW + 90)), MAX_INCOMING_DUELS)
        self.credit(14)
        with self.assertRaisesRegex(DuelError, "3 個"):
            self.invite(challenger=14, round_id=114, now=NOW + 90)

    def test_settled_immediate_rematch_requires_new_opponent_acceptance(self):
        self.invite()
        with patch(ROLL, side_effect=[6, 1]):
            first = self.store.respond(1, 11, 100, True, NOW)
        second = self.invite(round_id=101, now=NOW)
        self.assertEqual(second.status, "pending")
        self.assertEqual((self.wallet.balance(1, 10), self.wallet.balance(1, 11)), (15, 5))
        with patch(ROLL, side_effect=[1, 6]):
            settled = self.store.respond(1, 11, 101, True, NOW)
        self.assertEqual(settled.status, "settled")
        self.assertEqual((self.wallet.balance(1, 10), self.wallet.balance(1, 11)), (10, 10))
        self.assertNotEqual(first.round_id, settled.round_id)

    def test_expired_outgoing_can_be_replaced_after_real_deadline_cooldown_without_inbox_visit(self):
        self.invite()
        with self.assertRaisesRegex(DuelError, "30 秒"):
            self.invite(round_id=101, now=NOW + DUEL_TTL_SECONDS)
        later = self.invite(round_id=101, now=NOW + DUEL_TTL_SECONDS + DUEL_COOLDOWN_SECONDS)
        self.assertEqual(later.status, "pending")
        self.assertEqual(self.store.get(1, 100).status, "expired")

    def test_simultaneous_new_outgoing_invitations_cannot_bypass_limit(self):
        def invite(round_id):
            try:
                return self.invite(round_id=round_id)
            except DuelError:
                return None
        with ThreadPoolExecutor(max_workers=8) as pool:
            invitations = list(pool.map(invite, range(100, 108)))
        self.assertEqual(sum(invitation is not None for invitation in invitations), 1)
        self.assertEqual(len(self.store.incoming(1, 11, NOW)), 1)
        self.assertEqual((self.wallet.balance(1, 10), self.wallet.balance(1, 11)), (10, 10))

    def test_incoming_and_recent_are_member_scoped_and_support_restart(self):
        self.credit(12)
        self.invite()
        self.invite(challenger=11, opponent=12, round_id=200)
        self.assertEqual([item.round_id for item in self.store.incoming(1, 11, NOW)], [100])
        self.assertEqual([item.round_id for item in self.store.recent(1, 11, NOW)], [200, 100])
        self.assertEqual(self.store.recent(2, 11, NOW), [])
        self.assertEqual(self.store.recent(1, 99, NOW), [])
        self.store.respond(1, 11, 100, False, NOW)
        for index in range(1, 5):
            self.invite(round_id=100 + index, now=NOW + index * 30)
            self.store.respond(1, 11, 100 + index, False, NOW + index * 30)
        self.store = DuelStore(CheckinStore(self.path))
        self.assertEqual([item.round_id for item in self.store.recent(1, 10, NOW + 120)], [104, 103, 102])

    def test_accept_rechecks_each_players_funds_and_future_checkin(self):
        self.invite()
        self.adjust(11, -9)
        with patch(ROLL, side_effect=AssertionError("unfunded must not roll")):
            with self.assertRaises(InsufficientCoins):
                self.store.respond(1, 11, 100, True, NOW)
        self.assertEqual(self.store.get(1, 100).status, "pending")
        self.credit(11, when=WHEN + timedelta(days=1), interaction=12)
        self.adjust(10, -10, request=501)
        with patch(ROLL, side_effect=AssertionError("unfunded challenger must not roll")):
            with self.assertRaises(InsufficientCoins):
                self.store.respond(1, 11, 100, True, NOW)
        self.adjust(10, 5, request=502)
        with patch(ROLL, side_effect=[1, 6]):
            self.store.respond(1, 11, 100, True, NOW)
        self.assertEqual((self.wallet.balance(1, 10), self.wallet.balance(1, 11)), (0, 16))

    def test_blackjack_reservation_and_outstanding_winnings_rechecked_before_roll(self):
        self.invite(stake=6)
        self.adjust(11, MAX_COIN_VALUE - 20)
        blackjack = BlackjackStore(self.wallet)
        with patch("features.club_blackjack._new_deck", return_value=deck()):
            blackjack.begin(1, 11, 300, 5)
        with patch(ROLL, side_effect=AssertionError("liability overflow must not roll")):
            with self.assertRaises(CoinBalanceOverflow):
                self.store.respond(1, 11, 100, True, NOW)
        self.adjust(11, -1, request=501)
        with patch(ROLL, side_effect=[1, 6]):
            self.store.respond(1, 11, 100, True, NOW)
        self.assertEqual(blackjack.act(1, 11, 300, 0, "stand").balance, MAX_COIN_VALUE)

    def test_blackjack_reserved_stake_cannot_be_spent_by_duel(self):
        self.invite()
        with patch("features.club_blackjack._new_deck", return_value=deck()):
            BlackjackStore(self.wallet).begin(1, 11, 300, 7)
        with patch(ROLL, side_effect=AssertionError("reserved funds must not roll")):
            with self.assertRaises(InsufficientCoins):
                self.store.respond(1, 11, 100, True, NOW)
        self.assertEqual(self.wallet.balance(1, 11), 3)

    def test_concurrent_accepts_commit_exactly_one_roll_pair(self):
        self.invite()
        with patch(ROLL, side_effect=[6, 1]) as rng:
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(lambda _: DuelStore(self.wallet).respond(1, 11, 100, True, NOW), range(8)))
        self.assertTrue(all(result == results[0] for result in results))
        self.assertEqual(rng.call_count, 2)
        self.assertEqual((self.wallet.balance(1, 10), self.wallet.balance(1, 11)), (15, 5))

    def test_concurrent_different_duels_cannot_spend_same_opponents_stake(self):
        self.credit(12)
        self.invite(stake=7)
        self.invite(challenger=12, round_id=101, stake=7)
        def accept(round_id):
            try:
                return self.store.respond(1, 11, round_id, True, NOW)
            except InsufficientCoins:
                return None
        with patch(ROLL, side_effect=[6, 1]) as rng:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(accept, (100, 101)))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual(rng.call_count, 2)
        self.assertEqual(self.wallet.balance(1, 11), 3)
        self.assertEqual(sum(self.wallet.balance(1, user) for user in (10, 11, 12)), 30)

    def test_accept_decline_race_returns_one_terminal_state(self):
        self.invite()
        with patch(ROLL, side_effect=[6, 1]) as rng:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda accept: self.store.respond(1, 11, 100, accept, NOW), (True, False)))
        self.assertEqual(results[0], results[1])
        self.assertIn(rng.call_count, (0, 2))
        self.assertEqual(sum(self.wallet.balance(1, user) for user in (10, 11)), 20)

    def test_duel_and_admin_race_does_not_apply_stale_removal_or_overdraw(self):
        self.invite()
        def accept():
            try:
                return self.store.respond(1, 11, 100, True, NOW)
            except InsufficientCoins:
                return None
        def remove():
            try:
                return self.wallet.adjust_coins(1, 50, 11, 500, -7, "合成", WHEN, 10)
            except StaleCoinPreview:
                return None
        with patch(ROLL, side_effect=[6, 1]):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = [future.result() for future in (pool.submit(accept), pool.submit(remove))]
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertIn(self.wallet.balance(1, 11), (3, 5))

    def test_duel_and_dice_race_rechecks_shared_available_balance(self):
        self.invite()
        def accept():
            try:
                return self.store.respond(1, 11, 100, True, NOW)
            except InsufficientCoins:
                return None
        def dice():
            try:
                return self.wallet.play_dice(1, 11, 200, "small", 7)
            except InsufficientCoins:
                return None
        with patch(ROLL, side_effect=[6, 1]), patch("features.daily_checkin.secrets.randbelow", return_value=0):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = [future.result() for future in (pool.submit(accept), pool.submit(dice))]
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertIn(self.wallet.balance(1, 11), (3, 5))

    def test_roll_and_write_failures_roll_back_both_sides_then_allow_retry(self):
        self.invite()
        with patch(ROLL, side_effect=[6, OSError("entropy unavailable")]):
            with self.assertRaises(OSError):
                self.store.respond(1, 11, 100, True, NOW)
        with connect_sqlite(self.path) as db:
            db.execute("""CREATE TRIGGER reject_duel BEFORE UPDATE ON club_coin_duels
                WHEN NEW.status='settled' BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
        with patch(ROLL, side_effect=[6, 1]), self.assertRaises(sqlite3.IntegrityError):
            self.store.respond(1, 11, 100, True, NOW)
        self.assertEqual(self.store.get(1, 100).status, "pending")
        self.assertEqual((self.wallet.balance(1, 10), self.wallet.balance(1, 11)), (10, 10))
        with connect_sqlite(self.path) as db:
            db.execute("DROP TRIGGER reject_duel")
        self.store = DuelStore(CheckinStore(self.path))
        with patch(ROLL, side_effect=[1, 6]):
            result = self.store.respond(1, 11, 100, True, NOW)
        self.assertEqual((result.challenger_roll, result.opponent_roll), (1, 6))
        self.assertEqual((self.wallet.balance(1, 10), self.wallet.balance(1, 11)), (5, 15))

    def test_invite_and_result_claims_are_independent_atomic_and_not_retried_after_restart(self):
        self.invite()
        self.assertFalse(self.store.claim_once(1, 100))
        with ThreadPoolExecutor(max_workers=8) as pool:
            claims = list(pool.map(lambda _: self.store.claim_invite_once(1, 100, NOW), range(8)))
        self.assertEqual(sum(claims), 1)
        self.store = DuelStore(CheckinStore(self.path))
        with patch("features.club_duels.time.time", return_value=NOW):
            self.assertFalse(self.store.claim_invite_once(1, 100))
        with patch(ROLL, side_effect=[6, 1]):
            self.store.respond(1, 11, 100, True, NOW)
        with ThreadPoolExecutor(max_workers=8) as pool:
            claims = list(pool.map(lambda _: self.store.claim_once(1, 100), range(8)))
        self.assertEqual(sum(claims), 1)
        self.assertFalse(DuelStore(CheckinStore(self.path)).claim_once(1, 100))
        self.assertFalse(self.store.claim_once(2, 100))
        self.assertEqual((self.wallet.balance(1, 10), self.wallet.balance(1, 11)), (15, 5))

    def test_large_offsetting_duel_and_admin_totals_use_exact_shared_wallet(self):
        amount = MAX_COIN_VALUE // 4
        self.adjust(10, amount)
        for index in range(5):
            self.adjust(11, amount, request=501 + index * 2)
            self.invite(round_id=100 + index, stake=amount, now=NOW)
            with patch(ROLL, side_effect=[6, 1]):
                self.store.respond(1, 11, 100 + index, True, NOW)
            self.adjust(10, -amount, request=502 + index * 2)
            self.assertEqual(self.wallet.balance(1, 11), 10)
        self.adjust(10, -amount, request=520)
        self.wallet = CheckinStore(self.path)
        self.assertEqual((self.wallet.balance(1, 10), self.wallet.balance(1, 11)), (10, 10))
        self.assertIs(type(self.wallet.balance(1, 10)), int)
        with connect_sqlite(self.path) as db:
            with self.assertRaisesRegex(sqlite3.OperationalError, "integer overflow"):
                db.execute("SELECT SUM(challenger_delta) FROM club_coin_duels WHERE guild=1").fetchone()


if __name__ == "__main__":
    unittest.main()
