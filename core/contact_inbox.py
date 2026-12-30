"""One live private inbox. Release backups contain the empty schema only."""
import asyncio
import os
import stat
import time

from core.sqlite_storage import connect_sqlite

MAX_AGE = 7 * 86400
MAX_OPEN = 256
FILENAME = 'private_helper_inbox.sqlite3'
# backup_runtime.py runs standalone on the previous image. Keep its schema in sync.
SCHEMA = ('CREATE TABLE private_helper_case_v1 (notice INTEGER PRIMARY KEY, '
          'submitted REAL NOT NULL, sender INTEGER NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL)')


class CaseStore:
    """Use plain DELETE journalling, not persistent WAL or an exported case history."""
    def __init__(self, directory):
        self.path = directory / FILENAME

    def _connect(self):
        info = self.path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                or info.st_mode & 0o077):
            raise ValueError('Unsafe private inbox file')
        db = connect_sqlite(self.path)
        try:
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('PRAGMA secure_delete=ON')
            db.execute('PRAGMA temp_store=MEMORY')
            if db.execute('PRAGMA journal_mode').fetchone() != ('delete',):
                raise ValueError('Unexpected private inbox journal')
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT sql FROM sqlite_master').fetchall() != [(SCHEMA,)]:
                raise ValueError('Unexpected private inbox schema')
            return db
        except BaseException:
            db.close()
            raise

    def start(self):
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
            with connect_sqlite(self.path) as db:
                db.execute(SCHEMA)
        with self._connect() as db:
            db.execute('DELETE FROM private_helper_case_v1 WHERE submitted<=?', (time.time()-MAX_AGE,))
            return db.execute('SELECT notice, submitted FROM private_helper_case_v1').fetchall()

    def put(self, key, uid, kind, body, submitted):
        with self._connect() as db:
            if db.execute('SELECT count(*) FROM private_helper_case_v1').fetchone()[0] >= MAX_OPEN:
                raise ValueError('Inbox full')
            db.execute('INSERT INTO private_helper_case_v1 VALUES (?,?,?,?,?)',
                       (key, submitted, uid, kind, body))

    def read(self, key):
        with self._connect() as db:
            now = time.time()
            return db.execute('SELECT sender, kind, body FROM private_helper_case_v1 '
                              'WHERE notice=? AND submitted>? AND submitted<=?',
                              (key, now-MAX_AGE, now)).fetchone()

    def clear(self, key):
        with self._connect() as db:
            return db.execute('DELETE FROM private_helper_case_v1 WHERE notice=?', (key,)).rowcount


class Inbox:
    def __init__(self, directory):
        self.store = CaseStore(directory)
        self.closed = False
        self.lock = asyncio.Lock()
        self.readers = {}
        self.timers = {}
        self.deadlines = {}
        self.senders = {}

    async def start(self):
        for key, submitted in await asyncio.to_thread(self.store.start):
            self._schedule(key, submitted)

    def throttled(self, uid):
        return self.closed or uid in self.senders

    def reserve_sender(self, uid):
        if self.throttled(uid):
            return False
        self.senders[uid] = asyncio.get_running_loop().call_later(60, self.senders.pop, uid, None)
        return True

    def _schedule(self, key, submitted):
        self.deadlines[key] = submitted + MAX_AGE
        delay = max(0, self.deadlines[key] - time.time())
        self.timers[key] = asyncio.get_running_loop().call_later(delay, self._due, key)

    def current(self, key):
        return not self.closed and time.time() < self.deadlines.get(key, 0)

    def _due(self, key):
        asyncio.create_task(self.expire(key))

    async def put(self, key, uid, kind, body, submitted):
        if self.closed or key in self.timers or len(self.timers) >= MAX_OPEN:
            raise RuntimeError('Inbox unavailable')
        await asyncio.to_thread(self.store.put, key, uid, kind, body, submitted)
        if not self.closed:
            self._schedule(key, submitted)

    async def expire(self, key):
        async with self.lock:
            if self.closed or key not in self.timers:
                return
            try:
                await self.clear(key)
            except Exception:
                # Never expose errors containing case data. Reads enforce the deadline independently.
                if not self.closed:
                    self.timers[key] = asyncio.get_running_loop().call_later(30, self._due, key)
            self._dismiss(key)

    def _dismiss(self, key):
        for view in self.readers.pop(key, set()):
            asyncio.create_task(view.erase())

    async def read(self, key):
        if self.closed or key not in self.timers:
            return None
        row = await asyncio.to_thread(self.store.read, key)
        if not row:
            await self.clear(key)
            self._dismiss(key)
        return None if self.closed else row

    async def clear(self, key):
        deleted = await asyncio.to_thread(self.store.clear, key)
        self.deadlines.pop(key, None)
        handle = self.timers.pop(key, None)
        if handle:
            handle.cancel()
        return bool(deleted)

    def shutdown(self):
        self.closed = True
        for handle in (*self.senders.values(), *self.timers.values()):
            handle.cancel()
        for key in list(self.readers):
            self._dismiss(key)
        self.timers.clear()
        self.deadlines.clear()
        self.senders.clear()
