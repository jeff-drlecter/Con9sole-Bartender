"""Disposable, single-owner SQLite journal for the two pinned lab releases."""
from hashlib import sha256
from pathlib import Path
import sqlite3


class SnapshotMismatch(ValueError):
    """The local history does not match the independently retained checkpoint."""


class Journal:
    def __init__(self, path, policy, *, witness, create=False):
        # Only the test harness provisions a new history. Recovery never creates one.
        path = Path(path).resolve()
        witness = Path(witness).resolve()
        if path.parent in witness.parents or witness.parent in path.parents:
            raise ValueError('checkpoint must be outside the restored directory')
        if create:
            path.touch(mode=0o600, exist_ok=False)
            witness.touch(mode=0o600, exist_ok=False)
        if path.exists() and witness.exists() and path.samefile(witness):
            raise ValueError('shared checkpoint file')
        self.db = sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=0)
        try:
            # One transaction across two files. Never accept WAL or an in-memory
            # database here. Only the main file is in the simulated restore set.
            self.db.execute('ATTACH DATABASE ? AS guard', (witness.as_uri() + '?mode=rw',))
            for name in ('main', 'guard'):
                if self.db.execute(f'PRAGMA {name}.journal_mode').fetchone() != ('delete',):
                    raise ValueError('rollback journal required')
                self.db.execute(f'PRAGMA {name}.synchronous=FULL')
            self.db.execute('PRAGMA locking_mode=EXCLUSIVE')
            self.db.execute('BEGIN EXCLUSIVE')
            if create:
                self.db.execute('CREATE TABLE main.history (id INTEGER PRIMARY KEY, event TEXT NOT NULL)')
                self.db.execute('CREATE TABLE guard.tip (instance BLOB, step INTEGER, digest TEXT)')
                self.db.execute("INSERT INTO guard.tip VALUES (randomblob(16), 0, '')")
            tip = self.db.execute('SELECT instance, step, digest FROM guard.tip LIMIT 2').fetchall()
            if len(tip) != 1 or type(tip[0][0]) is not bytes or len(tip[0][0]) != 16:
                raise SnapshotMismatch('invalid checkpoint')
            instance, step, digest = tip[0]
            self.checksum = sha256(instance + policy.encode())
            if create:
                digest = self.checksum.hexdigest()
                self.db.execute('INSERT INTO main.history VALUES (0, ?)', (digest,))
                self.db.execute('UPDATE guard.tip SET digest=?', (digest,))
            rows = self.db.execute('SELECT id, event FROM main.history ORDER BY id LIMIT 8').fetchall()
            if not rows or len(rows) > 7:
                raise ValueError('missing or incompatible release history')
            self.used, self.live = [], []
            self.count = 0
            self.last = None
            for index, event in rows[1:]:
                if index != self.count + 1:
                    raise ValueError('incomplete release history')
                self._advance(event)
            if rows[0] != (0, self.checksum.hexdigest()):
                raise ValueError('inconsistent release history')
            if (step, digest) != (self.count, self.checksum.hexdigest()):
                raise SnapshotMismatch('restored or divergent release history')
            self.db.commit()
        except BaseException:
            self.db.close()
            raise

    def _advance(self, event):
        # Each version can be attempted, promoted after its probe, then retired once.
        # A late failure of the standby must never demote the current version.
        if event in ('try0', 'try1') and int(event[-1]) == len(self.used) and self.live == self.used:
            self.used.append(len(self.used))
        elif event in ('ok0', 'ok1') and self.last == 'try' + event[-1] and self.live == self.used[:-1]:
            self.live.append(int(event[-1]))
        elif event in ('drop0', 'drop1') and int(event[-1]) in self.live:
            self.live.remove(int(event[-1]))
        else:
            raise ValueError('invalid release history')
        self.last = event
        self.count += 1
        self.checksum.update(event.encode('ascii'))

    def record(self, operation, index):
        event = operation + str(index)
        try:
            with self.db:
                before = self.count, self.checksum.hexdigest()
                self.db.execute('INSERT INTO main.history VALUES (?, ?)', (self.count + 1, event))
                self._advance(event)
                digest = self.checksum.hexdigest()
                self.db.execute('UPDATE main.history SET event=? WHERE id=0', (digest,))
                updated = self.db.execute(
                    'UPDATE guard.tip SET step=?, digest=? WHERE step=? AND digest=?',
                    (self.count, digest, *before))
                if updated.rowcount != 1:
                    raise SnapshotMismatch('checkpoint update refused')
        except BaseException:
            # Never continue accepting writes with an uncertain commit.
            self.db.close()
            raise
