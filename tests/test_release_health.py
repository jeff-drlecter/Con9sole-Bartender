"""Isolated terminal evidence with actual plan and heartbeat readbacks."""
from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
import unittest
from dataclasses import replace
from unittest.mock import patch

from scripts import release_health as h


class Health(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = time.time()
        self.file = self.root / 'squad_plans.json'
        self.file.write_bytes(b'{"plans":{}}')
        self.db = self.root / 'community_outcomes.sqlite3'
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executescript("""
                CREATE TABLE outcome_sessions (id);
                CREATE TABLE outcome_attendance (id);
                CREATE TABLE outcome_coplay (id);
                CREATE TABLE outcome_meta (key, stamp);
                INSERT INTO outcome_meta VALUES ('coplay_since', 1);
                CREATE TABLE outcome_observer_runs (run TEXT PRIMARY KEY, started REAL, last_success REAL, failures INTEGER NOT NULL);
            """)
        self.beat(self.now - 1)
        self.images = dict(target='2'*64, previous='1'*64, policy='3'*64, recover=True)
        self.req = h.Request('b'*40, 'abc', '12.1', 'image', '4'*64,
                             hashlib.sha256(self.file.read_bytes()).hexdigest(),
                             5, self.now-177, self.now-180, 2, 'a'*40, 'c'*40, 'prior', 'vol_test')
        self.boot = h.Boot('abc', 'vol_test', h._image('b'*40, '2'*64),
                           'b'*40, 'b'*40, 'first', self.now-150, 'a'*32)
        self.binding = h.request_digest(self.req, self.images)
        self.enterContext(patch.dict(os.environ, APP_COMMIT=self.boot.running,
                                     DRINK_DATA_DIR=str(self.root), RSS_DIGEST_CONFIG=str(self.root/'missing')))
        self.run_check = self.enterContext(patch.object(h.subprocess, 'run'))

    def beat(self, stamp):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('DELETE FROM outcome_observer_runs')
            db.execute('INSERT INTO outcome_observer_runs VALUES (?,?,?,0)', ('a'*32,self.now-140,stamp))

    def prepare(self):
        return h.prepare(lambda: self.boot, self.boot, self.req, self.images, int(self.now+60))

    def read(self, health):
        return health('abc', self.boot.image, self.binding).validate(self.boot.running, self.boot.active)

    def test_known_and_unknown_are_distinct_and_no_verdict_is_cached(self):
        health = self.prepare()
        self.assertTrue(self.read(health))
        self.beat(self.now-125)
        report = health('abc', self.boot.image, self.binding)
        self.assertFalse(report.validate('b'*40, 'b'*40))
        self.assertEqual(report.results, (True,)*5 + (False,) + (True,)*3)
        for unknown in (None, self.now+100, self.now-151, 'unknown'):
            self.beat(unknown)
            with self.assertRaises((ValueError, TypeError)):
                self.read(health)
        self.beat(self.now)
        self.assertTrue(self.read(health))
        expected = ['scripts/'+n+'.py' for n in h.verify_release.CHECKS if n != h._COMMUNITY]
        self.assertEqual([c.args[0][-1] for c in self.run_check.call_args_list], expected)
        for call in self.run_check.call_args_list:
            self.assertIs(call.kwargs['check'], True)
            self.assertLessEqual(call.kwargs['timeout'], 30)
            self.assertEqual(call.kwargs['stdout'], subprocess.DEVNULL)

    def test_reconnect_discards_both_recent_and_stale_previous_samples(self):
        for age in (10, 130):
            self.beat(self.now-age)
            before = self.prepare()
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute('INSERT INTO outcome_observer_runs VALUES (?,?,NULL,1)', ('b'*32,self.now-5))
            with self.assertRaises(ValueError):
                self.read(before)
            self.boot = replace(self.boot, observer='b'*32)
            after = self.prepare()
            with self.assertRaises(ValueError):
                self.read(after)
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute('UPDATE outcome_observer_runs SET last_success=? WHERE run=?', (self.now,'b'*32))
            self.assertTrue(self.read(after))
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute('INSERT INTO outcome_observer_runs VALUES (?,?,?,0)', ('c'*32,self.now-5,self.now))
            with self.assertRaises(ValueError):
                self.read(after)
            self.boot = replace(self.boot, observer='a'*32)

    def test_unrecorded_disconnect_invalidates_prepared_reader(self):
        before = self.prepare()
        self.boot = replace(self.boot, observer='b'*32)
        with self.assertRaises(ValueError):
            self.read(before)
        with self.assertRaises(ValueError):
            self.read(self.prepare())

    def test_recovery_checks_previous_dual_version(self):
        self.boot = replace(self.boot, image=h._image('a'*40, '1'*64), running='a'*40, active='c'*40)
        with patch.dict(os.environ, APP_COMMIT=self.boot.running):
            self.assertTrue(self.read(self.prepare()))
            self.boot = replace(self.boot, active='a'*40)
            with self.assertRaises(ValueError):
                self.prepare()

    def test_drift_unknown_exit_and_expiry_never_produce_a_negative(self):
        health = self.prepare()
        with self.assertRaises(ValueError):
            health('abc', self.boot.image, '5'*64)
        with patch.object(h.time, 'monotonic', return_value=time.monotonic()+31):
            with self.assertRaises(ValueError):
                self.read(health)
        self.boot = replace(self.boot, instance='restarted')
        with self.assertRaises(ValueError):
            self.read(health)
        self.run_check.side_effect = subprocess.CalledProcessError(1, 'unavailable')
        with self.assertRaises(subprocess.CalledProcessError):
            self.prepare()

    def test_plan_changed_or_removed(self):
        health = self.prepare()
        self.file.write_bytes(b'{}')
        with self.assertRaises(ValueError):
            self.read(health)
        self.file.unlink()
        with self.assertRaises(FileNotFoundError):
            self.read(health)
