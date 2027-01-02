"""Single, explicitly migrated authority for a direct observation (not a deployer).

Only trusted local code supplies the independent monotonic witness and the
authorised handoff. No initialization, takeover, expiry unlock or recovery
from a missing ledger at runtime. No GitHub job can choose a lock owner.
"""
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import os
import sqlite3
import stat
import time

from scripts import voice_observation_authority as auth
from scripts.voice_observation_authority import _require, _text

CURRENT = ContextVar('direct_authority', default=None)
# Kept separate from the immutable observation history. The entire old lock
# must be quiesced, reconciled and sealed before provisioning this authority.
_SCHEMA = """CREATE TABLE handoffs (
    epoch INTEGER PRIMARY KEY, claim TEXT NOT NULL UNIQUE, approval TEXT NOT NULL UNIQUE,
    attempt TEXT NOT NULL UNIQUE, scope TEXT NOT NULL UNIQUE,
    phase TEXT NOT NULL CHECK (phase IN ('held','uncertain','closed'))
)"""
_SINGLE = "CREATE UNIQUE INDEX one_active ON handoffs((1)) WHERE phase != 'closed'"


@dataclass(frozen=True)
class Witness:
    # Independent, protected high-water record. Never read from the snapshot
    # or request. A transition must compare-and-swap the complete witness.
    generation: str
    epoch: int
    phase: str
    digest: str
    sole_authority: bool


@dataclass(frozen=True)
class Grant:
    generation: str
    epoch: int
    approval: str
    issued: int
    expires: int
    scope: str


def intent(evidence):
    """Authenticated host request, never an assertion of lock ownership."""
    gate = evidence.lock
    _require(type(gate) is dict and set(gate) == {'scope', 'actor', 'missing', 'request'}
             and gate['scope'] == 'work' and gate['missing'] == [])
    row = gate['request']
    _require(type(row) is dict and set(row) == {'claim', 'owner', 'ticket', 'candidate', 'pr'}
             and gate['actor'] == row['owner'])
    return auth._binding(evidence, row)


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def scope(evidence):
    return _digest(intent(evidence))


class Fence:
    """The host pins one DB and implements durable read/CAS outside its restore domain."""

    def __init__(self, path, grant, authority):
        self.path, self.grant, self.authority = path, grant, authority
        self.identity = self._file()
        self.pid = os.getpid()
        self.start = time.monotonic()
        self.created = self.wall = time.time()

    def _file(self):
        path = self.path
        _require(path.is_absolute() and path.resolve(strict=True) == path)
        auth._private(path.parent, stat.S_ISDIR)
        return auth._private(path, stat.S_ISREG)

    @contextmanager
    def _transaction(self, write=False):
        _require(self.identity == self._file() and self.pid == os.getpid())
        mode = 'rw' if write else 'ro'
        with closing(sqlite3.connect(f'{self.path.as_uri()}?mode={mode}', uri=True,
                                     timeout=.1, isolation_level=None)) as db:
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('PRAGMA fullfsync=ON')
            db.execute('PRAGMA synchronous=EXTRA')
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            _require(db.execute('PRAGMA journal_mode').fetchone() == ('delete',))
            _require(sorted(r[0] for r in db.execute(
                'SELECT sql FROM sqlite_master WHERE sql IS NOT NULL')) == sorted((_SCHEMA, _SINGLE, auth._GENERATION)))
            _require(db.execute('SELECT value FROM generation').fetchall() == [(self.grant.generation,)])
            yield db
            _require(self.identity == self._file())
            db.commit()
        _require(self.identity == self._file())

    def _grant(self, release):
        grant = self.grant
        _text(auth._ID, grant.generation)
        _text(auth._ID, grant.approval)
        _require(type(grant.epoch) is int and grant.epoch > 0)
        data = intent(release)
        _require(_digest(data) == grant.scope)
        self._fresh()
        return grant.epoch, data['claim'], grant.approval, data['attempt'], grant.scope

    def _fresh(self):
        grant = self.grant
        now = time.time()
        _require(type(grant.issued) is int and type(grant.expires) is int
                 and grant.issued <= self.created <= self.wall <= now < grant.expires <= grant.issued + auth.PAIR_WINDOW
                 and self.start <= time.monotonic() < self.start + (grant.expires - self.created))
        self.wall = now

    def _witness(self, db):
        # Bind all spent approvals, including older closed rounds. Removing
        # history must not make a formerly spent approval usable again.
        history = hashlib.sha256()
        epoch, phase = 0, 'closed'
        for row in db.execute('SELECT * FROM handoffs ORDER BY epoch'):
            _require(row[0] == epoch + 1 and phase == 'closed')
            history.update(json.dumps(row, separators=(',', ':')).encode())
            epoch, phase = row[0], row[-1]
        return Witness(self.grant.generation, epoch, phase, history.hexdigest(), True)

    @staticmethod
    def _latest(db):
        return db.execute('SELECT * FROM handoffs ORDER BY epoch DESC LIMIT 1').fetchone()

    def _check(self, db):
        expected = self._witness(db)
        actual = self.authority.read()
        _require(type(actual) is Witness and actual.sole_authority is True
                 and type(actual.epoch) is int and actual == expected)
        return expected

    def _advance(self, db, previous):
        # An ambiguous external commit leaves a mismatch. Never repair it
        # here and never grant a new owner on timeout or process death.
        desired = self._witness(db)
        _require(self.authority.compare_and_swap(previous, desired) is True)
        _require(self._check(db) == desired)

    def claim(self, release):
        row = self._grant(release)
        with self._transaction(True) as db:
            before = self._check(db)
            _require(before.phase == 'closed' and before.epoch + 1 == row[0])
            self._fresh()
            db.execute("INSERT INTO handoffs VALUES (?,?,?,?,?,'held')", row)
            self._advance(db, before)
        self.check(release)

    def check(self, release):
        row = self._grant(release)
        with self._transaction() as db:
            _require(self._latest(db) == (*row, 'held'))
            self._check(db)
        self._fresh()
        fields = intent(release)
        _require(_digest(fields) == self.grant.scope)
        return fields

    def seal(self, release):
        """Freeze ownership for reconciliation. Never grants permission to mutate."""
        row = self._grant(release)
        with self._transaction(True) as db:
            _require(self._latest(db) == (*row, 'held'))
            before = self._check(db)
            self._fresh()
            db.execute("UPDATE handoffs SET phase='uncertain' WHERE epoch=?", (row[0],))
            self._advance(db, before)
        self._fresh()

    def require_sealed(self, release):
        """Read back the irreversible reservation, never accept an unlocked row."""
        row = self._grant(release)
        with self._transaction() as db:
            _require(self._latest(db) == (*row, 'uncertain'))
            self._check(db)
        self._fresh()

    def reconcile(self):
        """Protected host independently checks actual terminal evidence, even after expiry."""
        with self._transaction(True) as db:
            before = self._check(db)
            row = self._latest(db)
            _require(row and row[0] == self.grant.epoch and row[2] == self.grant.approval
                     and row[4] == self.grant.scope and row[5] in ('held', 'uncertain'))
            _require(self.authority.reconciled(before) is True)
            db.execute("UPDATE handoffs SET phase='closed' WHERE epoch=?", (row[0],))
            self._advance(db, before)
