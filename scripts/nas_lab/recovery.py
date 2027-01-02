"""Abrupt exit of a synthetic writer only. No machine, volume or service control."""
from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def check(db, count):
    require(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)], 'integrity')
    require(db.execute('PRAGMA user_version').fetchone() == (1,), 'schema')
    rows = db.execute('SELECT id, exp, receipt FROM entries ORDER BY id').fetchall()
    require(rows == [(i, 1, f'r{i}') for i in range(1, count + 1)], 'receipt or EXP mismatch')


def append(db, i):
    db.execute('INSERT INTO entries VALUES (?, 1, ?) ON CONFLICT(receipt) DO NOTHING', (i, f'r{i}'))


def _worker(stage):
    """Only invoked in a new private temporary directory, with no path arguments."""
    if stage == 'seed':
        require(not any(Path.cwd().iterdir()), 'refuse to seed existing data')
    uri = 'file:lab.db?mode=' + ('rwc' if stage == 'seed' else 'rw')
    with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
        require(db.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',), 'no WAL')
        db.execute('PRAGMA synchronous=FULL')
        db.execute('PRAGMA wal_autocheckpoint=0')
        if stage == 'seed':
            db.execute('PRAGMA user_version=1')
            db.execute('CREATE TABLE entries(id INTEGER PRIMARY KEY, exp INTEGER, receipt TEXT UNIQUE)')
            with db:
                for i in range(1, 101):
                    append(db, i)
            check(db, 100)
            with closing(sqlite3.connect('snapshot.db')) as snapshot:
                db.backup(snapshot)
                check(snapshot, 100)
            return 'v1 ready'
        if stage == 'interrupt':
            check(db, 100)
            with db:
                append(db, 101)
            db.execute('BEGIN IMMEDIATE')
            append(db, 102)
            check(db, 102)
            require(Path('lab.db-wal').stat().st_size > 32, 'empty WAL')
            print('v2 committed 101 pending 102', flush=True)
            os._exit(97)  # No commit, close or Python shutdown hooks.
        require(stage in ('recover', 'return'), 'unknown stage')
        check(db, 101)
        with db:
            append(db, 101)
        check(db, 101)
        if stage == 'recover':
            print('v2 recovered 101 simulated unhealthy', flush=True)
            raise SystemExit(17)
        return 'v1 ready 101'


def _step(folder, stage, code, marker):
    start = monotonic()
    boot = (f'import sys; sys.path.insert(0, {str(Path(__file__).resolve().parent)!r}); '
            'from recovery import _worker; print(_worker(sys.argv[1]))')
    result = subprocess.run(
        [sys.executable, '-IB', '-c', boot, stage], cwd=folder, env={},
        capture_output=True, timeout=12, text=True,
    )
    require((result.returncode, result.stdout, result.stderr) == (code, marker + '\n', ''),
            f'unexpected worker outcome at {stage}')
    return round((monotonic() - start) * 1000, 3)


def _partial_frames(folder):
    # Manufacture one complete transaction in a disposable copy, never the returned database.
    source = folder / 'frames.db'
    with closing(sqlite3.connect((folder / 'lab.db').as_uri() + '?mode=ro', uri=True)) as live:
        with closing(sqlite3.connect(source)) as writer:
            live.backup(writer)
            check(writer, 101)
            require(writer.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',), 'no WAL')
            writer.execute('PRAGMA wal_autocheckpoint=0')
            with writer:
                append(writer, 102)
            check(writer, 102)
            base = source.read_bytes()
            wal = (folder / 'frames.db-wal').read_bytes()
    require(len(wal) > 64, 'no new transaction')
    recovered = []
    for size in (0, 1, 24, len(wal) // 2, len(wal) - 1, len(wal)):
        db = folder / f'prefix-{size}.db'
        db.write_bytes(base)
        Path(str(db) + '-wal').write_bytes(wal[:size])
        count = 102 if size == len(wal) else 101
        with closing(sqlite3.connect(db)) as copy:
            check(copy, count)
            with copy:
                append(copy, 102)
        with closing(sqlite3.connect(db)) as copy:
            check(copy, 102)
        recovered.append(count)
    return recovered


def replay(parent, pressure):
    with TemporaryDirectory(dir=parent, prefix='recovery-') as tmp:
        folder = Path(tmp).resolve()
        pressure()
        seed = _step(folder, 'seed', 0, 'v1 ready')
        snapshot = folder / 'snapshot.db'
        fingerprint = hashlib.sha256(snapshot.read_bytes()).digest()
        pressure()
        crash = _step(folder, 'interrupt', 97, 'v2 committed 101 pending 102')
        require((folder / 'lab.db-wal').stat().st_size > 32, 'missing WAL')
        pressure()
        restart = _step(folder, 'recover', 17, 'v2 recovered 101 simulated unhealthy')
        pressure()
        (folder / 'return.once').touch(exist_ok=False)
        restored = _step(folder, 'return', 0, 'v1 ready 101')
        require(hashlib.sha256(snapshot.read_bytes()).digest() == fingerprint, 'snapshot changed')
        with closing(sqlite3.connect(snapshot.as_uri() + '?mode=ro', uri=True)) as old:
            check(old, 100)
        pressure()
        counts = _partial_frames(folder)
        return dict(seed_ms=seed, crash_ms=crash, restart_ms=restart, rollback_ms=restored,
                    snapshot=100, committed=101, duplicate=0, rollback_count=1, partial=counts)
