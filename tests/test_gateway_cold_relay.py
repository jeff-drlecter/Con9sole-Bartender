"""Synthetic-only bindings and startup drain checks. No SDK or external transport."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest

from gateway_cold_relay import ColdSender, IID
from gateway_sender import stage


class ColdTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'test.sqlite3'
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE forms(form TEXT PRIMARY KEY, actor TEXT);
            CREATE TABLE attempts(iid TEXT PRIMARY KEY);
            CREATE TABLE jobs(iid TEXT PRIMARY KEY, digest TEXT, state TEXT);
            INSERT INTO forms VALUES('form', '100'), ('other', '101');
        """)
        self.card = {'type': 4, 'data': {'flags': 64, 'content': '公會',
                                         'allowed_mentions': {'parse': []}}}
        self.job = [IID, 'form', self.card]
        self.calls = []
        self.sender = ColdSender(self.db, self.card, lambda: 10.1)

    def enqueue(self):
        self.assertEqual(self.sender.retain(10., self.job), 'stored')
        self.assertTrue(stage(self.db, *self.job))

    def accept(self, iid, card, digest):
        self.calls.append((iid, card))
        return ['accepted', iid, digest]

    def test_orphan_recipe_is_not_authority(self):
        self.sender.retain(10., self.job)
        self.assertEqual(self.sender.dispatch(self.accept), 'held')
        self.assertFalse(self.calls)

    def test_missing_tables_at_first_start(self):
        self.db.execute('DROP TABLE jobs')
        self.assertEqual(self.sender.dispatch(self.accept), 'held')
        self.sender.retain(10., self.job)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(ColdSender(db, self.card, lambda: 10.2).dispatch(self.accept), 'held')
        self.assertFalse(self.calls)

    def test_unrelated_sqlite_errors_are_not_swallowed(self):
        self.enqueue()
        self.db.execute('ALTER TABLE jobs RENAME COLUMN digest TO unexpected')
        with self.assertRaises(sqlite3.OperationalError):
            self.sender.dispatch(self.accept)
        self.assertFalse(self.calls)

    def test_wrong_owner_or_interaction(self):
        for iid, form in [(IID, 'other'), ('wrong', 'form')]:
            with self.assertRaises(AssertionError):
                self.sender.retain(10., [iid, form, self.card])

    def test_changed_card_claim_or_time_binding(self):
        self.enqueue()
        self.assertEqual(self.sender.reserve(), 'armed')
        for sql in ("UPDATE recipe SET started=10.05", "UPDATE recipe SET form='other'",
                    "UPDATE jobs SET digest='invalid'", "DELETE FROM attempts",
                    "INSERT INTO forms VALUES('form', '100')"):
            with self.subTest(sql=sql):
                self.db.execute(sql)
                self.assertIsNone(self.sender.pending())
                self.db.rollback()
                self.assertIsNotNone(self.sender.pending())
        self.assertFalse(self.calls)

    def test_changed_template(self):
        self.enqueue()
        self.card['data']['content'] = 'changed'
        self.assertEqual(self.sender.dispatch(self.accept), 'held')
        self.assertFalse(self.calls)

    def test_deadline_crossed_at_commit(self):
        self.enqueue()
        self.sender.clock = iter([11.49, 11.5]).__next__
        self.assertEqual(self.sender.dispatch(self.accept), 'held')
        self.assertEqual(self.db.execute('SELECT state FROM jobs').fetchone(), ('uncertain',))
        self.assertFalse(self.calls)

    def test_bad_ack_and_cold_replay(self):
        self.enqueue()

        def mismatch(iid, card, digest):
            self.accept(iid, card, digest)
            return ['accepted', 'wrong', digest]

        self.assertEqual(self.sender.dispatch(mismatch), 'uncertain')
        with closing(sqlite3.connect(self.path)) as db:
            retry = ColdSender(db, self.card, lambda: 10.2)
            self.assertEqual(retry.dispatch(self.accept), 'held')
        self.assertEqual(len(self.calls), 1)

    def test_two_recoveries_only_one_dispatch(self):
        self.enqueue()
        self.assertEqual(self.sender.reserve(), 'armed')
        barrier = Barrier(2)

        def recover():
            with closing(sqlite3.connect(self.path)) as db:
                sender = ColdSender(db, self.card, lambda: 10.2)
                barrier.wait(timeout=3)
                return sender.dispatch(self.accept)

        with ThreadPoolExecutor(max_workers=2) as pool:
            answers = [pool.submit(recover) for _ in range(2)]
            self.assertEqual(sorted(f.result() for f in answers), ['confirmed', 'held'])
        self.assertEqual(self.calls, [(IID, self.card)])
