"""Disposable, single-owner SQLite journal for the two pinned lab releases."""
from hashlib import sha256
from pathlib import Path
import sqlite3


class Journal:
    def __init__(self, path, policy, *, create=False):
        # Only the test harness provisions a new history. Recovery never creates one.
        path = Path(path).absolute()
        if create:
            path.touch(mode=0o600, exist_ok=False)
        self.db = sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=0)
        try:
            # Detect incomplete/corrupt history, including loss of a trailing drop.
            # This is not an independent witness against restoring an entire old DB.
            self.checksum = sha256(policy.encode())
            self.db.execute('PRAGMA synchronous=FULL')
            self.db.execute('PRAGMA locking_mode=EXCLUSIVE')
            self.db.execute('BEGIN EXCLUSIVE')
            if create:
                self.db.execute('CREATE TABLE history (id INTEGER PRIMARY KEY, event TEXT NOT NULL)')
                self.db.execute('INSERT INTO history VALUES (0, ?)', (self.checksum.hexdigest(),))
            rows = self.db.execute('SELECT id, event FROM history ORDER BY id LIMIT 8').fetchall()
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
                self.db.execute('INSERT INTO history VALUES (?, ?)', (self.count + 1, event))
                self._advance(event)
                self.db.execute('UPDATE history SET event=? WHERE id=0', (self.checksum.hexdigest(),))
        except BaseException:
            # Never continue accepting writes with an uncertain commit.
            self.db.close()
            raise
