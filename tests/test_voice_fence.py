"""Offline host-side failover and duplicate admission tests."""
from contextlib import closing
from dataclasses import asdict, replace
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
import uuid

from scripts import voice_fence as lock
from test_voice_observation_authority import inputs as original


def proposal(release):
    row = dict(release.lock['holder'])
    del row['phase']
    return replace(release, lock=dict(scope='work', actor=row['owner'], missing=[], request=row))


def inputs(plan):
    return proposal(original(plan))


class Independent:
    # Only the single SQLite transaction holder writes in this local fixture.
    # Production needs actual independent durable CAS, not this fixture.
    def __init__(self, path):
        self.path = path
        self.terminal = False

    def read(self):
        return lock.Witness(**json.loads(self.path.read_text()))

    def compare_and_swap(self, old, new):
        if self.read() != old:
            return False
        self.path.write_text(json.dumps(asdict(new)))
        return True

    def reconciled(self, witness):
        return self.terminal and self.read() == witness


def setup(root, release):
    path = root/'authority.db'
    path.touch(mode=0o600)
    now = int(time.time())
    grant = lock.Grant('a'*32, 1, 'b'*32, now-1, now+180, lock.scope(release))
    with closing(sqlite3.connect(path)) as db:
        db.execute(lock.auth._GENERATION)
        db.execute(lock._SCHEMA)
        db.execute(lock._SINGLE)
        db.execute('INSERT INTO generation VALUES (?)', (grant.generation,))
        db.commit()
    authority = Independent(root/'witness')
    fence = lock.Fence(path, grant, authority)
    with closing(sqlite3.connect(path)) as db:
        authority.path.write_text(json.dumps(asdict(fence._witness(db))))
    return fence


def contender(path, grant, authority, release, start):
    candidate = lock.Fence(path, grant, authority)
    start.wait(8)
    try:
        candidate.claim(release)
    except (sqlite3.Error, ValueError):
        os._exit(9)
    os._exit(0)  # no cleanup or inferred handoff on process exit


class FenceTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.one = inputs('1'*64)
        self.two = inputs('1'*64)
        self.two.lock['request']['claim'] = str(uuid.uuid4())
        self.two.runner['GITHUB_RUN_ATTEMPT'] = '3'
        self.a = setup(root, self.one)
        self.b = self.next(self.two)

    def next(self, release, approval='f'*32):
        grant = replace(self.a.grant, epoch=2, approval=approval, scope=lock.scope(release))
        return lock.Fence(self.a.path, grant, self.a.authority)

    def test_two_processes_one_winner_even_after_process_loss(self):
        ctx = multiprocessing.get_context('spawn')
        start = ctx.Barrier(2)
        workers = [ctx.Process(target=contender, args=(f.path, replace(f.grant, epoch=1),
                                                       f.authority, item, start))
                   for f, item in ((self.a, self.one), (self.b, self.two))]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(12)
        self.assertCountEqual([p.exitcode for p in workers], [0,9])
        with self.assertRaises(ValueError):
            self.b.claim(self.two)

    def test_seal_once_then_terminal_proof_and_retained_history(self):
        self.a.claim(self.one)
        self.a.seal(self.one)
        for call in (lambda:self.a.check(self.one), lambda:self.a.seal(self.one),
                     lambda:self.b.claim(self.two), self.a.reconcile):
            with self.assertRaises(ValueError):
                call()
        self.a.authority.terminal = True
        self.a.reconcile()
        for change in ('claim','attempt','approval'):
            item = inputs('1'*64)
            if change != 'claim':
                item.lock['request']['claim'] = str(uuid.uuid4())
            if change != 'attempt':
                item.runner['GITHUB_RUN_ATTEMPT'] = '3'
            with self.assertRaises(sqlite3.IntegrityError):
                self.next(item, 'b'*32 if change == 'approval' else 'f'*32).claim(item)
        self.b.claim(self.two)
        with self.assertRaises(ValueError):
            self.a.check(self.one)
        with closing(sqlite3.connect(self.b.path)) as db:
            db.execute('DELETE FROM handoffs WHERE epoch=1')
            db.commit()
        with self.assertRaises(ValueError):
            self.b.check(self.two)

    def test_prior_snapshot_lost_witness_and_ambiguous_commit_all_hold(self):
        old = self.a.path.read_bytes()
        self.a.claim(self.one)
        self.a.path.write_bytes(old)
        with self.assertRaises(ValueError):
            self.a.claim(self.one)
        self.a.authority.path.unlink()
        with self.assertRaises(FileNotFoundError):
            self.a.claim(self.one)

    def test_unknown_cas_result_is_not_permission_to_retry(self):
        update = self.a.authority.compare_and_swap
        self.a.authority.compare_and_swap = lambda *args: update(*args) and None
        with self.assertRaises(ValueError):
            self.a.claim(self.one)
        self.a.authority.compare_and_swap = update
        with self.assertRaises(ValueError):
            self.a.claim(self.one)

    def test_expiry_scope_and_authority_changes_hold(self):
        with self.assertRaises(ValueError):
            self.a.claim(original('1'*64))
        self.a.claim(self.one)
        with self.assertRaises(ValueError):
            self.a.check(self.two)
        prev = self.a.authority.read()
        revoked = replace(prev, sole_authority=False)
        self.a.authority.compare_and_swap(prev, revoked)
        with self.assertRaises(ValueError):
            self.a.check(self.one)
        self.a.authority.compare_and_swap(revoked, prev)
        self.a.grant = replace(self.a.grant, expires=int(time.time()))
        with self.assertRaises(ValueError):
            self.a.check(self.one)
