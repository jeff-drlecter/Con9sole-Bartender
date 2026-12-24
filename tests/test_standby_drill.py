"""Isolated exercise for two distinct site copies, without platform access."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from scripts.standby_drill import Exercise, Hold, Owner, drill, read_state


class StandbyDrillTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lab = Exercise(Path(tmp.name).resolve())
        self.fly = self.lab.initial
        self.lab.record(self.fly, 1)

    def transfer(self, owner):
        return self.lab.receive(owner, *self.lab.seal(owner))

    def test_race_single_winner_reverse_restore_and_dedup(self):
        self.assertEqual(drill(), dict(mode='offline-only', contenders=2, admitted=1,
                                       stale_writers_blocked=2, initial=100, returned=101,
                                       exp=101, duplicates=0, real_messages=0))

    def test_missing_witness_blocks_even_current_owner(self):
        self.lab.witness.unlink()
        with self.assertRaises(sqlite3.OperationalError):
            self.lab.record(self.fly, 2)
        self.assertFalse(self.lab.witness.exists())

    def test_freeze_survives_reopen_and_failed_health(self):
        snapshot = self.transfer(self.fly)
        for stopped, healthy in [(False, True), (None, True), (1, True), (True, None), (True, False)]:
            with self.assertRaises(Hold):
                self.lab.activate(self.fly, snapshot, stopped=stopped, healthy=healthy)
        self.assertFalse(self.lab.data(Owner('nas', 2)).exists())
        with self.assertRaises(Hold):
            self.lab.record(self.fly, 2)
        nas = self.lab.activate(self.fly, snapshot, stopped=True, healthy=True)
        self.assertEqual(self.lab.record(nas, 2), 1)
        self.assertEqual(len(read_state(self.lab.data(self.fly))), 1)
        self.assertEqual(len(read_state(self.lab.data(nas))), 2)

    def test_old_valid_receipt_copy_cannot_win_a_later_handoff(self):
        first = self.transfer(self.fly)
        nas = self.lab.activate(self.fly, first, stopped=True, healthy=True)
        self.lab.record(nas, 2)
        second = self.transfer(nas)
        fly = self.lab.activate(nas, second, stopped=True, healthy=True)
        self.lab.record(fly, 3)
        latest = self.transfer(fly)
        with self.assertRaises(Hold):
            self.lab.activate(fly, first, stopped=True, healthy=True)
        with self.assertRaises(Hold):
            self.lab.record(self.fly, 4)
        new = self.lab.activate(fly, latest, stopped=True, healthy=True)
        self.assertEqual(len(read_state(self.lab.data(new))), 3)

    def test_mixed_stores_stale_or_uncertain_delivery_rejected(self):
        site = self.lab.data(self.fly)
        (site / 'plans.json').write_text(json.dumps([]))
        with self.assertRaises(Hold):
            self.lab.seal(self.fly)
        (site / 'plans.json').write_text(json.dumps([1]))
        with closing(sqlite3.connect(site / 'receipts.db')) as db, db:
            db.execute("UPDATE receipts SET delivery='unknown'")
        with self.assertRaises(Hold):
            self.lab.seal(self.fly)
        with self.assertRaises(Hold):
            self.lab.record(self.fly, 1)

    def test_corrupt_or_absent_authority_cannot_select_an_arbitrary_writer(self):
        with closing(sqlite3.connect(self.lab.witness)) as db, db:
            db.execute('INSERT INTO authority SELECT * FROM authority')
        with self.assertRaises(Hold):
            self.lab.record(self.fly, 2)
        with closing(sqlite3.connect(self.lab.witness)) as db, db:
            db.execute('DELETE FROM authority')
        with self.assertRaises(Hold):
            self.lab.record(self.fly, 2)

    def test_lost_primary_after_seal_needs_independent_confirmation(self):
        copy = self.transfer(self.fly)
        root = self.lab.data(self.fly)
        root.rename(root.with_name('unreachable'))
        with self.assertRaises(Hold):
            self.lab.activate(self.fly, copy, stopped=None, healthy=True)
        nas = self.lab.activate(self.fly, copy, stopped=True, healthy=True)
        self.assertEqual(read_state(self.lab.data(nas)), [(1, 1, 'sent')])
