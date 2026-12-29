"""Synthetic search jobs. No network or live accounts."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest

from gateway_sender import PrivateRelay, claim, confirm, fingerprint, stage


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

    def private(self, **changes):
        self.db.execute("INSERT INTO forms VALUES ('mine', '100')")
        data = dict(flags=64, allowed_mentions={'parse': []}, content='公會')
        data.update(changes)
        self.job = ['42', 'mine', {'type': 4, 'data': data}]
        self.arrivals = []
        self.assertTrue(stage(self.db, *self.job))
        return self.relay()

    def relay(self):
        return PrivateRelay(self.db, 10, self.job, lambda: 10.1)

    def ack(self, iid, payload):
        self.arrivals.append((iid, payload))
        return ['accepted', iid, fingerprint(*self.job)]

    def test_only_survivor_can_finish_its_reservation(self):
        relay = self.private()
        self.assertTrue(relay.reserve())
        self.assertEqual(self.relay().deliver(self.ack), 'held')
        self.assertEqual(relay.deliver(self.ack), 'confirmed')
        self.assertEqual(relay.deliver(self.ack), 'held')
        self.assertEqual(self.relay().deliver(self.ack), 'held')
        self.assertEqual(self.arrivals, [('42', self.job[2])])

    def test_lost_sender_cannot_rebuild_a_grant_from_uncertain(self):
        self.assertTrue(self.private().reserve())
        self.assertEqual(self.relay().deliver(self.ack), 'held')
        self.assertFalse(self.arrivals)

    def test_deadline_does_not_restart_and_is_checked_after_commit(self):
        relay = self.private()
        relay.clock = lambda: 9
        self.assertEqual(relay.deliver(self.ack), 'held')
        relay.clock = iter([10.1, 11.5]).__next__
        self.assertEqual(relay.deliver(self.ack), 'held')
        self.assertFalse(self.arrivals)

    def test_lost_ack_never_rearms(self):
        relay = self.private()

        def timeout(iid, payload):
            self.ack(iid, payload)
            self.assertEqual(relay.deliver(self.ack), 'held')
            raise TimeoutError

        self.assertEqual(relay.deliver(timeout), 'uncertain')
        self.assertEqual(self.relay().deliver(self.ack), 'held')
        self.assertEqual(len(self.arrivals), 1)

    def test_refuse_public_even_when_digest_matches(self):
        self.assertEqual(self.private(flags=0).deliver(self.ack), 'held')
        self.assertFalse(self.arrivals)

    def test_refuse_mentions_even_when_digest_matches(self):
        relay = self.private(allowed_mentions={'parse': ['users']})
        self.assertEqual(relay.deliver(self.ack), 'held')
        self.assertFalse(self.arrivals)

    def test_recheck_content_and_attempt(self):
        relay = self.private()
        self.job[2]['data']['content'] = 'changed'
        self.assertEqual(self.relay().deliver(self.ack), 'held')
        self.assertTrue(relay.reserve())
        self.db.execute("DELETE FROM attempts")
        self.assertEqual(relay.deliver(self.ack), 'held')
        self.assertFalse(self.arrivals)
