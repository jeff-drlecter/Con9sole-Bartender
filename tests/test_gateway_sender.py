"""Synthetic search jobs. No network or live accounts."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest

from gateway_sender import claim, confirm, fingerprint, stage


class SenderTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'test.sqlite3'
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE forms(form TEXT PRIMARY KEY, actor TEXT);
            CREATE TABLE attempts(iid TEXT PRIMARY KEY);
            CREATE TABLE jobs(iid TEXT PRIMARY KEY, digest TEXT, state TEXT);
            INSERT INTO forms VALUES ('first', '100'), ('other', '101');
        """)
        self.job = ('1', 'first', {'synthetic': 'example'})
        self.digest = fingerprint(*self.job)
        self.assertTrue(stage(self.db, *self.job))

    def test_only_one_concurrent_recovery_claim(self):
        ready = Barrier(2)
        def recover():
            with closing(sqlite3.connect(self.path)) as db:
                ready.wait(timeout=3)
                return claim(db, '1', self.digest)

        with ThreadPoolExecutor(max_workers=2) as pool:
            answers = [pool.submit(recover) for _ in range(2)]
            self.assertEqual(sorted(item.result() for item in answers), [False, True])
        self.assertFalse(stage(self.db, *self.job))
        self.assertFalse(claim(self.db, '1', self.digest))

    def test_bad_payload_or_receipt_cannot_change_state(self):
        ack = ['accepted', '1', self.digest]
        self.assertFalse(confirm(self.db, '1', self.digest, ack))
        self.assertFalse(claim(self.db, '1', fingerprint('1', 'first', {})))
        self.assertFalse(claim(self.db, '2', self.digest))
        self.assertTrue(claim(self.db, '1', self.digest))
        for wrong in (None, {}, ['accepted', '2', self.digest],
                      ['accepted', '1', 'wrong'], ['failed', '1', self.digest]):
            self.assertFalse(confirm(self.db, '1', self.digest, wrong))
            self.assertFalse(claim(self.db, '1', self.digest))
        self.assertTrue(confirm(self.db, '1', self.digest, ack))
        self.assertFalse(claim(self.db, '1', self.digest))
        self.assertFalse(confirm(self.db, '1', self.digest, ack))

    def test_unauthorized_form_or_enqueue_failure_rolls_back(self):
        with self.assertRaises(ValueError):
            stage(self.db, '2', 'other', {})
        self.db.executescript("""
            INSERT INTO forms VALUES ('mine', '100');
            CREATE TRIGGER reject_job BEFORE INSERT ON jobs
            BEGIN SELECT RAISE(ABORT, 'interrupted'); END;
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            stage(self.db, '2', 'mine', {})
        self.assertEqual(self.db.execute('SELECT count(*) FROM forms').fetchone(), (2,))
        self.assertEqual(self.db.execute('SELECT iid FROM attempts').fetchall(), [('1',)])
