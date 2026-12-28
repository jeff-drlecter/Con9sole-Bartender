"""Claim boundaries for the disposable search experiment."""
import asyncio
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from gateway_restart import accept_offer, cleanup_group
from gateway_restart_owner import Receipts


class RecoveryTests(unittest.TestCase):
    def test_claim_survives_reopen_and_duplicate_offer(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'synthetic.sqlite3'
            with closing(sqlite3.connect(path)) as db, db:
                Receipts(db, 'normal')
                db.execute("INSERT INTO forms VALUES ('example', 'field', '100')")
            self.assertEqual(accept_offer(folder, '1', 'example', 'result'), ('1', 'result'))
            self.assertIsNone(accept_offer(folder, '1', 'example', 'duplicate'))
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute('SELECT * FROM attempts').fetchall(), [('1',)])
                self.assertFalse(db.execute('SELECT * FROM forms').fetchall())

    def test_bad_offer_cannot_create_attempt(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'synthetic.sqlite3'
            with closing(sqlite3.connect(path)) as db, db:
                Receipts(db, 'normal')
                db.execute("INSERT INTO forms VALUES ('other', 'field', '101')")
            for form in ('other', 'missing'):
                with self.assertRaises(AssertionError):
                    accept_offer(folder, '2', form, 'result')
            with closing(sqlite3.connect(path)) as db:
                self.assertFalse(db.execute('SELECT * FROM attempts').fetchall())
                self.assertEqual(db.execute('SELECT actor FROM forms').fetchall(), [('101',)])

    def test_cleanup_never_targets_own_group(self):
        with patch('os.killpg') as send:
            for group in (os.getpgrp(), 0, 1, -1):
                with self.assertRaises(AssertionError):
                    asyncio.run(cleanup_group(group))
            send.assert_not_called()
