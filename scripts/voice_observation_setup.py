"""Explicit first installation of non-secret state. Never run at Bot startup."""
from contextlib import closing
import os
import secrets
import sqlite3
import stat

from scripts import voice_observation_identity as identity
from scripts.voice_observation_authority import _GENERATION, _SCHEMA, _private, _require


def inventory():
    """Configuration presence only. Never open the private key or connect to the agent."""
    root = identity._folder(False)
    _private(root.parent, stat.S_ISDIR)
    _require(identity._public(root.parent/'observer.initialised') == identity._public(root/'generation'))
    _private(root/'use.sqlite3', stat.S_ISREG)
    missing = []
    for name in ('approver.pub', 'signer.pub', 'signer.sock', 'local.crt', 'peer.crt', 'local.key'):
        try:
            _private(root/name, stat.S_ISSOCK if name == 'signer.sock' else stat.S_ISREG)
        except FileNotFoundError:
            missing.append(name)
    return tuple(missing)


def _create(path, data=b''):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'wb') as dest:
        dest.write(data)
        dest.flush()
        os.fsync(dest.fileno())


def initialize():
    """An existing directory OR marker, including a partial install, requires review."""
    root = identity._CONTROLLER
    parent = root.parent
    _require(parent.is_absolute() and parent.resolve(strict=True) == parent)
    _private(parent, stat.S_ISDIR)
    _require(not os.path.lexists(root))
    generation = secrets.token_hex(16)
    _create(parent/'observer.initialised', generation.encode('ascii'))
    root.mkdir(mode=0o700)
    _private(root, stat.S_ISDIR)
    path = root/'use.sqlite3'
    _create(path)
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)) as db:
        db.execute('PRAGMA fullfsync=ON')
        db.execute('PRAGMA synchronous=EXTRA')
        db.execute('BEGIN IMMEDIATE')
        db.execute(_SCHEMA)
        db.execute(_GENERATION)
        db.execute('INSERT INTO generation VALUES (?)', (generation,))
        db.commit()
        _require(db.execute('PRAGMA quick_check').fetchall() == [('ok',)])
    _create(root/'generation', generation.encode('ascii'))
