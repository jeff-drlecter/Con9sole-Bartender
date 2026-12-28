"""Synthetic current slots, no live member data."""
import asyncio
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from gateway_multi_lookup import initialize, latest, retain
from gateway_private_lookup import Lookup, TTL
from gateway_sender import fingerprint


class MultiTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = sqlite3.connect(self.root / 'multi.sqlite3')
        self.addCleanup(self.db.close)
        initialize(self.db)
        self.owner = ('1', '72', '100', 'joined')
        self.other = ('1', '72', '101', 'joined')
        self.card = '喺主選單可以咁搵：\n• 公會列表'
        self.second = '喺主選單可以咁搵：\n• 今晚有空'
        self.assertTrue(self.save(9, self.card))

    def save(self, iid, body, key=None):
        return retain(self.db, key or self.owner, iid, 10., 'hk', body)

    def read(self, key=None, age=0):
        return latest(self.root, key or self.owner, lambda: 10. + age)

    def test_numeric_submission_order_not_completion_or_timestamp(self):
        self.assertTrue(self.save(10, self.second))
        self.assertFalse(self.save(9, self.card))
        self.assertFalse(self.save(10, self.card))
        self.assertEqual(self.read(), (self.second, 10 + TTL, 10))

    def test_identical_text_keeps_separate_owners_and_receipts(self):
        self.assertTrue(self.save(10, self.card, self.other))
        self.assertEqual(self.read()[2], 9)
        self.assertEqual(self.read(self.other)[2], 10)
        self.assertTrue(self.save(11, self.second))
        self.assertEqual(self.read(self.other), (self.card, 10 + TTL, 10))

    def test_each_scope_field_and_expiry(self):
        for n in range(4):
            changed = list(self.owner)
            changed[n] = 'different'
            self.assertIsNone(self.read(tuple(changed)))
        self.assertIsNone(self.read(age=-.01))
        self.assertIsNotNone(self.read(age=TTL-.01))
        self.assertIsNone(self.read(age=TTL))

    def test_unknown_body_does_not_leak_or_fall_back(self):
        self.assertTrue(self.save(10, 'unlisted text <#123>'))
        self.assertIsNone(self.read())
        self.assertNotIn('unlisted', ''.join(self.db.iterdump()))
        self.assertFalse(self.save(9, self.card))
        self.assertIsNone(self.read())

    def test_latest_state_or_proof_mismatch_never_selects_previous(self):
        for n, (column, value) in enumerate((
                ('template', fingerprint('static', 'hk', self.card)),
                ('state', 'confirmed'), ('state', 'unknown'), ('binding', 'changed'),
                ('started', 9.), ('iid', 1))):
            self.assertTrue(self.save(10+n, self.second))
            self.db.execute(f'UPDATE latest SET {column}=?', (value,))
            self.db.commit()
            self.assertIsNone(self.read())

    def test_changed_receipt_even_with_identical_text_is_not_substituted(self):
        async def press():
            with patch('gateway_private_lookup.identity', return_value=self.owner):
                source = Mock(id=55)
                panel = Lookup(self.root, lambda _: True, source,
                               lambda root, key: self.read(key))
                panel.bar = Mock(busy=False)
                panel.offered = self.read()
                self.assertTrue(self.save(10, self.card))
                panel.eligible = Mock(return_value=True)
                click = Mock(id=56, response=AsyncMock())
                with patch('gateway_private_lookup.monotonic', return_value=11.):
                    await panel.press(click)
                click.response.defer.assert_awaited_once()
                click.response.edit_message.assert_not_awaited()
                self.assertFalse(panel.used or panel.active or panel.bar.busy)
        asyncio.run(press())

    def test_missing_file_does_not_create_journal(self):
        path = self.root / 'multi.sqlite3'
        self.db.close()
        path.unlink()
        self.assertIsNone(self.read())
        self.assertFalse(path.exists())
