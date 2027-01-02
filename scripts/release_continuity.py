"""Read-only controller admission. Never provision, retire or unlock a store."""
from contextlib import closing
import hashlib
import json
import sqlite3
import stat

from scripts import voice_observation_identity as identity
from scripts.voice_observation_authority import _private, _require, _text, _ID


def verify(trust, plan):
    """Check the original store in place, not a copy supplied by a job.

    The installed gate validates the identity inside its write transaction.
    A quiescent but still writable 'work' scope is NOT proof of retirement.
    """
    generation = _text(_ID, trust.generation)
    root = identity._folder(False).parent
    folder = root / 'store'
    path = folder / 'release.sqlite3'

    def pins():
        return (_private(root, stat.S_ISDIR), _private(folder, stat.S_ISDIR),
                _private(path, stat.S_ISREG))

    original = pins()
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=.1)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        _require(db.execute('PRAGMA journal_mode').fetchone() == ('delete',))
        _require(db.execute('PRAGMA quick_check').fetchall() == [('ok',)])
        _require(db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                            "AND name IN ('identity','claims') ORDER BY name").fetchall()
                 == [('claims',), ('identity',)])
        _require(db.execute('SELECT scope FROM identity').fetchall() == [('retired:' + generation,)])
        rows = db.execute('SELECT * FROM claims ORDER BY rowid').fetchall()
        _require(rows and all(len(row) == 14 and row[6] == 'closed' and row[8] for row in rows)
                 and len({r[0] for r in rows}) == len(rows))
        digest = hashlib.sha256(json.dumps(rows, separators=(',', ':')).encode()).hexdigest()
        _require(digest == plan['legacy'] and pins() == original)
    _require(pins() == original)
