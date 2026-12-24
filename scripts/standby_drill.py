"""Offline two-site rehearsal. No network, live paths, service control or Bot.

The independent witness is simulated with a local SQLite file. Every synthetic
writer cooperates. Neither this file nor a NAS filesystem lock fences a real
Fly Machine. Real takeover remains manual and blocked without external proof.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier

from scripts.backup_runtime import backup
from scripts.offsite_backup import replicate, restore


BUILD = 'a' * 40  # Deliberately synthetic. A backup target is not runtime evidence.


class Hold(RuntimeError):
    """The exercise cannot safely make progress."""


@dataclass(frozen=True)
class Owner:
    site: str
    epoch: int


def check(condition):
    if not condition:
        raise Hold("Missing or inconsistent recovery evidence")


def read_state(root):
    with closing(sqlite3.connect((root / 'receipts.db').as_uri() + '?mode=ro', uri=True)) as db:
        check(db.execute('PRAGMA quick_check').fetchall() == [('ok',)])
        receipts = db.execute('SELECT id, exp, delivery FROM receipts ORDER BY id').fetchall()
    plans = json.loads((root / 'plans.json').read_bytes())
    check(all(status == 'sent' for _, _, status in receipts))
    check(plans == [row[0] for row in receipts])
    return receipts


def fingerprint(root):
    return hashlib.sha256(json.dumps(read_state(root)).encode()).hexdigest()


class Exercise:
    """Only temporary sites. Losing contact with the witness must stop all work."""

    def __init__(self, root):
        self.root = root
        self.witness = root / 'witness.db'
        self.initial = Owner('fly', 1)
        first = self.data(self.initial)
        first.mkdir(mode=0o700)
        (first / 'plans.json').write_text('[]')
        with closing(sqlite3.connect(first / 'receipts.db')) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('CREATE TABLE receipts(id INTEGER PRIMARY KEY, exp INTEGER, delivery TEXT)')
        with closing(sqlite3.connect(self.witness)) as db, db:
            db.execute('CREATE TABLE authority(site TEXT, epoch INTEGER, digest TEXT, sealed TEXT)')
            db.execute('INSERT INTO authority VALUES ("fly", 1, ?, NULL)', (fingerprint(first),))
        for site in ('fly', 'nas'):
            (root / (site + '-vault')).mkdir(mode=0o700)

    def data(self, owner):
        check(owner.site in ('fly', 'nas') and type(owner.epoch) is int and owner.epoch > 0)
        return self.root / f'{owner.site}-{owner.epoch}'

    @contextmanager
    def exclusive(self, owner):
        # Independent connections serialize admissions and writer operations.
        # Never create a blank authority on loss or fall back to cached state.
        with closing(sqlite3.connect(self.witness.as_uri() + '?mode=rw', uri=True)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            rows = db.execute('SELECT * FROM authority LIMIT 2').fetchall()
            check(len(rows) == 1)
            site, epoch, digest, sealed = rows[0]
            check(owner == Owner(site, epoch))
            yield db, digest, sealed

    def record(self, owner, event):
        with self.exclusive(owner) as (control, digest, sealed):
            root = self.data(owner)
            check(sealed is None and fingerprint(root) == digest)
            with closing(sqlite3.connect((root / 'receipts.db').as_uri() + '?mode=rw', uri=True)) as db, db:
                added = db.execute("INSERT INTO receipts VALUES (?, 1, 'sent') "
                                   "ON CONFLICT(id) DO NOTHING", (event,)).rowcount
                ids = [r[0] for r in db.execute('SELECT id FROM receipts ORDER BY id')]
            (root / 'plans.json').write_text(json.dumps(ids))
            control.execute('UPDATE authority SET digest=?', (fingerprint(root),))
            return added

    def seal(self, owner):
        # Freeze the exercise's only writer for the ENTIRE multi-store capture.
        # A data change or crash between stores leaves the witness mismatched.
        with self.exclusive(owner) as (control, digest, sealed):
            root = self.data(owner)
            check(sealed is None and fingerprint(root) == digest)
            source, _ = backup(root, BUILD, environ={})
            pin = hashlib.sha256((source / 'manifest.json').read_bytes()).hexdigest()
            check(fingerprint(root) == digest)
            control.execute('UPDATE authority SET sealed=?', (pin,))
        return source, pin

    def receive(self, owner, source, pin):
        other = 'nas' if owner.site == 'fly' else 'fly'
        vault = self.root / (other + '-vault')
        return replicate(source, vault, target_sha=BUILD, manifest_sha256=pin)

    def activate(self, previous, snapshot, *, stopped, healthy):
        # Explicit fixture signals, not production checks or activation permissions.
        check(stopped is True and healthy is True)
        other = 'nas' if previous.site == 'fly' else 'fly'
        successor = Owner(other, previous.epoch + 1)
        with self.exclusive(previous) as (control, digest, pin):
            check(pin is not None and snapshot.parent == self.root / (other + '-vault'))
            check(hashlib.sha256((snapshot / 'manifest.json').read_bytes()).hexdigest() == pin)
            target = self.data(successor)
            restore(snapshot, target, target_sha=BUILD, manifest_sha256=pin)
            check(fingerprint(target) == digest)
            control.execute('UPDATE authority SET site=?, epoch=?, sealed=NULL', (other, successor.epoch))
        return successor


def race(lab, original, snapshot):
    barrier = Barrier(2)

    def contender():
        barrier.wait(timeout=10)
        try:
            return lab.activate(original, snapshot, stopped=True, healthy=True)
        except Hold:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = [w for w in pool.map(lambda _: contender(), range(2)) if w is not None]
    check(len(winners) == 1)
    return winners[0]


def drill():
    with TemporaryDirectory(prefix='c9-offsite-') as tmp:
        lab = Exercise(Path(tmp).resolve())
        original = lab.initial
        for event in range(1, 101):
            check(lab.record(original, event) == 1)
        source, pin = lab.seal(original)
        snapshot = lab.receive(original, source, pin)
        check(lab.receive(original, source, pin) == snapshot)
        for stopped, healthy in ((None, True), (False, True), (True, False)):
            try:
                lab.activate(original, snapshot, stopped=stopped, healthy=healthy)
            except Hold:
                continue
            raise Hold("Unexpected activation")
        nas = race(lab, original, snapshot)
        check(lab.record(nas, 100) == 0 and lab.record(nas, 101) == 1)
        source, pin = lab.seal(nas)
        returned = lab.activate(nas, lab.receive(nas, source, pin), stopped=True, healthy=True)
        for stale in (original, nas):
            try:
                lab.record(stale, 102)
            except Hold:
                continue
            raise Hold("Stale writer")
        check(lab.record(returned, 101) == 0)
        receipts = read_state(lab.data(returned))
        check(receipts == [(i, 1, 'sent') for i in range(1, 102)])
        return dict(mode='offline-only', contenders=2, admitted=1, stale_writers_blocked=2,
                    initial=100, returned=len(receipts), exp=sum(row[1] for row in receipts),
                    duplicates=0, real_messages=0)


if __name__ == '__main__':
    print(json.dumps(drill(), sort_keys=True))
