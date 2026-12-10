"""Private online backups, consistent per store, never a cross-store transaction.

JSON stores use atomic replacement; SQLite uses the backup API, including WAL.
Each copied store is reopened and checked before a ready manifest is published.
Do not restore old notification/XP databases on code rollback.
"""
from datetime import datetime, timezone
from contextlib import closing
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import uuid


OVERRIDES = ('STATS_DB_PATH', 'DRINK_STATE_PATH', 'GAME_ANNOUNCEMENTS_PATH',
             'ACTIVITY_REMINDER_PATH', 'SQUAD_CARDS_PATH')


MIN_READY_BACKUPS = 3
BACKUP_NAME = re.compile(r'[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}')


def verified_backup_bytes(folder):
    """Check the writer's manifest against the exact tree before trusting or pruning it."""
    marker = folder / 'manifest.json'
    if marker.is_symlink() or not marker.is_file():
        raise ValueError('Invalid release backup marker.')
    manifest = json.loads(marker.read_bytes())
    if (manifest.get('ready') is not True or not re.fullmatch(r'[0-9a-f]{40}', manifest['target_sha'])
            or not manifest['files']):
        raise ValueError('Invalid release backup manifest.')
    expected = {marker: None}
    directories = set()
    sqlite_sidecars = set()
    for item in manifest['files']:
        rel = Path(item['path'])
        if rel.is_absolute() or '..' in rel.parts or not rel.parts:
            raise ValueError('Invalid release backup file path.')
        path = folder / 'stores' / rel
        if path in expected or not re.fullmatch(r'[0-9a-f]{64}', item['sha256']):
            raise ValueError('Invalid release backup file entry.')
        expected[path] = item['sha256']
        if item['kind'] == 'sqlite':
            sqlite_sidecars.update((Path(str(path) + '-wal'), Path(str(path) + '-shm')))
        directories.update(p for p in path.parents if folder in p.parents)
    total = 0
    device = folder.parent.stat().st_dev
    if folder.stat().st_dev != device or folder.is_mount():
        raise ValueError('Unexpected mount in release backups.')
    for path in folder.rglob('*'):
        info = path.lstat()
        if info.st_dev != device or path.is_symlink() or path.is_mount():
            raise ValueError('Unexpected link or mount in release backup.')
        if path.is_dir() and path in directories:
            continue
        if not path.is_file() or info.st_nlink != 1:
            raise ValueError('Unexpected release backup contents.')
        # Earlier restore checks opened completed WAL-mode copies normally.
        # SQLite can leave an empty WAL and its shared-memory index in those copies.
        if path in sqlite_sidecars and path not in expected:
            if path.name.endswith('-wal') and info.st_size:
                raise ValueError('Release backup contains unverified WAL data.')
            total += info.st_blocks * 512
            continue
        if path not in expected:
            raise ValueError('Unexpected release backup contents.')
        digest = expected.pop(path)
        if digest is not None:
            with path.open('rb') as stream:
                if hashlib.file_digest(stream, 'sha256').hexdigest() != digest:
                    raise ValueError('Release backup checksum mismatch.')
        total += info.st_blocks * 512
    if expected:
        raise ValueError('Release backup is missing files.')
    return total


def ensure_backup_space(destination, required, prune):
    free = shutil.disk_usage(destination).free
    if free >= required:
        return 0
    if not prune:
        raise ValueError('Insufficient free space for checked backup.')
    # Names begin with the UTC creation time. Incomplete snapshots have no marker.
    ready = [p for p in destination.iterdir() if BACKUP_NAME.fullmatch(p.name)
             and not p.is_symlink() and p.is_dir() and (p / 'manifest.json').is_file()]
    ready.sort(key=lambda p: (p.name[:16], (p / 'manifest.json').lstat().st_mtime_ns, p.name))
    if len(ready) <= MIN_READY_BACKUPS:
        raise ValueError('Insufficient space while retaining three checked backups.')
    for folder in ready[-MIN_READY_BACKUPS:]:
        verified_backup_bytes(folder)
    # Prove the shortfall is recoverable before deleting the first snapshot.
    candidates = []
    reclaimable = 0
    for folder in ready[:-MIN_READY_BACKUPS]:
        reclaimable += verified_backup_bytes(folder)
        candidates.append(folder)
        if free + reclaimable >= required:
            break
    else:
        raise ValueError('Older checked backups cannot provide enough space.')
    removed = 0
    for folder in candidates:
        if shutil.disk_usage(destination).free >= required:
            break
        shutil.rmtree(folder)
        removed += 1
        print(f'Pruned checked release backup {folder.name}', flush=True)
    if shutil.disk_usage(destination).free < required:
        raise ValueError('Insufficient free space after pruning checked backups.')
    return removed


def backup(root, target, *, environ=None, prune_if_needed=False):
    root = Path(root).resolve(strict=True)
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _backup_locked(root, target, environ, prune_if_needed)
    finally:
        os.close(directory)


def _backup_locked(root, target, environ, prune_if_needed):
    env = os.environ if environ is None else environ
    if not re.fullmatch(r'[0-9a-f]{40}', target):
        raise ValueError('A full target commit SHA is required.')
    # External overrides need their own reviewed backup; never silently omit them.
    for name in OVERRIDES:
        if env.get(name):
            Path(env[name]).resolve().relative_to(root)
    destination = root / 'release_backups'
    if destination.is_symlink():
        raise ValueError('Backup directory must not be a symlink.')
    destination.mkdir(mode=0o700, exist_ok=True)
    destination.chmod(0o700)
    files = []
    for current, directories, names in os.walk(root, followlinks=False):
        parent = Path(current)
        if parent == root:
            directories[:] = [d for d in directories if d != destination.name]
        if any((parent / d).is_symlink() for d in directories):
            raise ValueError('Symlink in runtime directory; backup needs review.')
        for name in names:
            path = parent / name
            if path.is_symlink():
                raise ValueError('Symlink in runtime directory; backup needs review.')
            if not path.is_file():
                raise ValueError('Unsupported runtime entry; backup needs review.')
            if name.startswith('.env') or name.endswith(('-wal', '-shm', '-journal', '.tmp')):
                continue
            files.append(path)
    if not files:
        raise ValueError('Runtime is empty; refusing an empty backup.')
    required = 2 * sum(p.stat().st_size for p in files) + 1024 * 1024
    removed = ensure_backup_space(destination, required, prune_if_needed)
    folder = destination / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex)
    folder.mkdir(mode=0o700)
    manifest = dict(target_sha=target, started_at=datetime.now(timezone.utc).isoformat(),
                    consistency='per-store-online; not a global transaction', files=[])
    try:
        for path in sorted(files):
            relative = path.relative_to(root)
            output = folder / 'stores' / relative
            output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with path.open('rb') as stream:
                sqlite = stream.read(16) == b'SQLite format 3\x00'
            if path.suffix in ('.db', '.sqlite', '.sqlite3') and not sqlite:
                raise ValueError('Database header invalid; refusing an unchecked copy.')
            if sqlite:
                with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=10)) as source, closing(sqlite3.connect(output)) as copied:
                    source.backup(copied)
                    copied.execute('PRAGMA journal_mode=DELETE')
                    if copied.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                        raise ValueError('SQLite backup integrity check failed.')
                # Reopen into an isolated in-memory restore, never the live store.
                with closing(sqlite3.connect(output.as_uri() + '?mode=ro', uri=True)) as copied, closing(sqlite3.connect(':memory:')) as restored:
                    copied.backup(restored)
                    if restored.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                        raise ValueError('SQLite restore check failed.')
            else:
                payload = path.read_bytes()
                if path.suffix == '.json':
                    json.loads(payload)
                output.write_bytes(payload)
            output.chmod(0o600)
            digest = hashlib.sha256(output.read_bytes()).hexdigest()
            manifest['files'].append(dict(path=str(relative), sha256=digest,
                kind='sqlite' if sqlite else 'file', captured_at=datetime.now(timezone.utc).isoformat()))
        for item in manifest['files']:
            if hashlib.sha256((folder / 'stores' / item['path']).read_bytes()).hexdigest() != item['sha256']:
                raise ValueError('Backup readback failed.')
        manifest.update(ready=True, pruned_backups=removed, completed_at=datetime.now(timezone.utc).isoformat())
        marker = folder / 'manifest.json'
        marker.write_text(json.dumps(manifest, indent=2))
        marker.chmod(0o600)
        return folder, manifest
    except Exception:
        # Partial files remain private for diagnostics, without a ready marker.
        raise RuntimeError('Backup incomplete; deployment must stop.') from None


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('target')
    parser.add_argument('--prune-if-needed', action='store_true')
    args = parser.parse_args()
    folder, result = backup(os.getenv('DRINK_DATA_DIR') or '/data', args.target, prune_if_needed=args.prune_if_needed)
    print(json.dumps(dict(backup_ready=True, target_sha=result['target_sha'],
                         backup_id=folder.name, stores=len(result['files']),
                         consistency=result['consistency'], pruned_backups=result['pruned_backups'], restore_check='passed')))
