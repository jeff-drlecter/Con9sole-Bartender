"""No real Discord identities, journal writes by the reader or network calls."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from gateway_cold_relay import ColdSender, IID
from gateway_private_lookup import capture, read_result, TTL
from gateway_sender import stage


class LookupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / 'synthetic.sqlite3'
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE forms(form TEXT PRIMARY KEY, actor TEXT);
            CREATE TABLE attempts(iid TEXT PRIMARY KEY);
            CREATE TABLE jobs(iid TEXT PRIMARY KEY, digest TEXT, state TEXT);
            INSERT INTO forms VALUES('modal', '100');
        """)
        self.key = ('1', '72', '100', 'fixture-join')
        self.event = dict(id=IID, type=5, application_id='99', guild_id='1', channel_id='72',
                          data={'custom_id': 'modal'}, member=dict(joined_at=self.key[3],
                          user={'id': '100'}, permissions='1024'))
        self.card = dict(type=4, data=dict(content='公會', flags=64, allowed_mentions={'parse': []}))
        self.template = self.root / 'template.json'
        self.template.write_text(json.dumps(self.card))
        self.sender = ColdSender(self.db, self.card, lambda: 10.1)
        self.job = (IID, 'modal', self.card)

    def enqueue(self):
        capture(self.db, lambda data: None)(self.event)
        self.sender.retain(10., self.job)
        self.assertTrue(stage(self.db, *self.job))

    def read(self, delay=2, key=None):
        return read_result(self.root, key or self.key, lambda: 10 + delay)

    def test_unconfirmed_read_only_and_independent_of_delivery(self):
        self.enqueue()
        self.assertEqual(self.sender.fence(), 'fenced')
        before = self.path.read_bytes()
        for _ in range(2):
            self.assertEqual(self.read(), ('公會', 10 + TTL))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.sender.dispatch(self.fail), 'held')

    def test_wrong_scope_or_rejoin_and_event_cannot_replace_owner(self):
        self.enqueue()
        self.assertEqual(self.sender.fence(), 'fenced')
        capture(self.db, lambda data: None)(dict(self.event, guild_id='2'))
        for field in range(4):
            wrong = list(self.key)
            wrong[field] = 'other'
            self.assertIsNone(self.read(key=tuple(wrong)))
        self.assertIsNotNone(self.read())

    def test_expired_not_before_deadline_and_no_rearming(self):
        self.enqueue()
        self.assertIsNone(self.read(-1))
        self.assertIsNone(self.read(1.49))
        self.assertIsNotNone(self.read(1.5))
        self.assertEqual(self.sender.reserve(), 'armed')
        self.assertIsNone(self.read(1.49))
        self.assertIsNotNone(self.read(TTL-.01))
        self.assertIsNone(self.read(TTL))

    def test_confirmed_or_unknown_state_not_shown(self):
        self.enqueue()
        for state in ('confirmed', 'other', None):
            with self.db:
                self.db.execute('UPDATE jobs SET state=?', (state,))
            self.assertIsNone(self.read())

    def test_mismatched_body_or_missing_authority(self):
        self.enqueue()
        self.assertIsNotNone(self.read())
        self.template.write_text('{}')
        self.assertIsNone(self.read())
        self.template.write_text(json.dumps(self.card))
        self.db.execute('DELETE FROM source')
        self.db.commit()
        self.assertIsNone(self.read())

    def test_incomplete_or_missing_journal(self):
        self.assertIsNone(self.read())
        self.db.close()
        self.path.unlink()
        self.assertIsNone(self.read())
        self.assertFalse(self.path.exists())
