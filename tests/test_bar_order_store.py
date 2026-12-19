from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import unittest
from unittest.mock import patch

from core.sqlite_storage import connect_sqlite
from features.bar_order_store import Daily, answer_daily, open_daily
from features.daily_checkin import CheckinStore


class BarOrderStoreTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "checkins.sqlite"
        self.wallet = CheckinStore(self.path)
        self.now = datetime(2026, 12, 18, 15, 59, 59, tzinfo=timezone.utc)
        clock = self.enterContext(patch("features.bar_order_store.datetime"))
        clock.now.side_effect = lambda tz: self.now.astimezone(tz)

    def rows(self):
        with connect_sqlite(self.path) as db:
            return db.execute("SELECT * FROM bar_order_daily ORDER BY guild,user").fetchall()

    def test_wrong_answer_reopen_and_replayed_callbacks_preserve_solution_and_wallet(self):
        self.assertTrue(self.wallet.claim(1, 2, 99, self.now))
        balance = self.wallet.balance(1, 2)
        daily = open_daily(self.path, 1, 2)
        self.assertEqual(daily.day, date(2026, 12, 18))
        self.assertFalse(daily.solved)
        self.assertEqual(answer_daily(self.path, 1, 2, daily, False), daily)
        restarted = CheckinStore(self.path)
        self.assertEqual(open_daily(restarted.path, 1, 2), daily)
        solved = replace(daily, solved=True)
        for correct in (True, False, True):
            self.assertEqual(answer_daily(self.path, 1, 2, daily, correct), solved)
        self.assertEqual(open_daily(self.path, 1, 2), solved)
        self.assertEqual(restarted.balance(1, 2), balance)
        self.assertEqual(restarted.earned(1, 2), balance)

    def test_midnight_stale_answer_never_opens_new_day_or_replaces_newer_day(self):
        previous = self.now
        daily = open_daily(self.path, 1, 2)
        answer_daily(self.path, 1, 2, daily, True)
        before = self.rows()
        self.now = datetime(2026, 12, 18, 16, 0, tzinfo=timezone.utc)
        self.assertIsNone(answer_daily(self.path, 1, 2, daily, True))
        self.assertEqual(self.rows(), before)
        # Even a repeated seed cannot make yesterday's answer valid.
        with patch("features.bar_order_store.secrets.randbits", return_value=daily.seed):
            new = open_daily(self.path, 1, 2)
        self.assertEqual(new, Daily(date(2026, 12, 19), daily.seed, False))
        self.assertIsNone(answer_daily(self.path, 1, 2, daily, True))
        self.now = previous
        with self.assertRaises(ValueError):
            open_daily(self.path, 1, 2)
        self.assertIsNone(answer_daily(self.path, 1, 2, daily, True))
        self.assertEqual(self.rows(), [(1, 2, "2026-12-19", new.seed, 0)])

    def test_waiting_for_writer_across_midnight_uses_day_after_lock(self):
        daily = open_daily(self.path, 1, 2)
        waiting = Event()

        def tracked_connection(path):
            connection = connect_sqlite(path)
            connection.set_trace_callback(
                lambda sql: waiting.set() if sql == "BEGIN IMMEDIATE" else None)
            return connection

        with patch("features.bar_order_store.connect_sqlite", tracked_connection):
            with ThreadPoolExecutor(max_workers=1) as pool:
                with connect_sqlite(self.path) as lock:
                    lock.execute("BEGIN IMMEDIATE")
                    result = pool.submit(answer_daily, self.path, 1, 2, daily, True)
                    self.assertTrue(waiting.wait(timeout=3))
                    self.now = datetime(2026, 12, 18, 16, 0, tzinfo=timezone.utc)
                self.assertIsNone(result.result(timeout=5))
        self.assertEqual(self.rows(), [(1, 2, "2026-12-18", daily.seed, 0)])

    def test_unknown_card_wrong_seed_or_other_member_and_guild(self):
        card = Daily(date(2026, 12, 18), 10, False)
        self.assertIsNone(answer_daily(self.path, 1, 2, card, True))
        self.assertEqual(self.rows(), [])
        with patch("features.bar_order_store.secrets.randbits", side_effect=[10, 11, 12]):
            self.assertEqual(open_daily(self.path, 1, 2), card)
            open_daily(self.path, 1, 3)
            open_daily(self.path, 2, 2)
        self.assertIsNone(answer_daily(self.path, 1, 3, card, True))
        self.assertIsNone(answer_daily(self.path, 2, 2, card, True))
        answer_daily(self.path, 1, 2, card, True)
        self.assertFalse(open_daily(self.path, 1, 3).solved)
        self.assertFalse(open_daily(self.path, 2, 2).solved)
        self.assertEqual(self.wallet.balance(1, 2), 0)

    def test_concurrent_first_open_and_mixed_answers(self):
        start = Barrier(6, timeout=5)

        def play(index):
            start.wait()
            daily = open_daily(self.path, 1, 2)
            start.wait()
            answer_daily(self.path, 1, 2, daily, index % 2 == 0)
            return daily

        with ThreadPoolExecutor(max_workers=6) as pool:
            cards = list(pool.map(play, range(6)))
        self.assertEqual(len(set(cards)), 1)
        self.assertEqual(open_daily(self.path, 1, 2), replace(cards[0], solved=True))
        self.assertEqual(len(self.rows()), 1)

    def test_failed_write_can_retry_same_puzzle(self):
        daily = open_daily(self.path, 1, 2)
        with connect_sqlite(self.path) as db:
            db.execute("""CREATE TRIGGER interrupt BEFORE UPDATE ON bar_order_daily
                BEGIN SELECT RAISE(ABORT, 'failed write'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            answer_daily(self.path, 1, 2, daily, True)
        self.assertEqual(open_daily(self.path, 1, 2), daily)
        with connect_sqlite(self.path) as db:
            db.execute("DROP TRIGGER interrupt")
        self.assertTrue(answer_daily(self.path, 1, 2, daily, True).solved)
