"""Private online backups, consistent per store, never a cross-store transaction.

JSON stores use atomic replacement; SQLite uses the backup API, including WAL.
Each copied store is reopened and checked before a ready manifest is published.
Do not restore old notification/XP databases on code rollback.
"""
from calendar import monthrange
from datetime import datetime, timedelta, timezone
from contextlib import closing
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import uuid


OVERRIDES = ('STATS_DB_PATH', 'DRINK_STATE_PATH', 'GAME_ANNOUNCEMENTS_PATH',
             'ACTIVITY_REMINDER_PATH', 'SQUAD_CARDS_PATH')


MIN_READY_BACKUPS = 3
FIRST_LIMIT = 8
NORMAL_LIMIT = 3
POLICY_DIR = '.retention-v1'
OBSERVATION_DIR = '.comparison-v1'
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


def completed_backups(destination):
    # Names begin with UTC creation time. Never consider partial snapshots.
    ready = [p for p in destination.iterdir() if BACKUP_NAME.fullmatch(p.name)
             and not p.is_symlink() and p.is_dir() and (p / 'manifest.json').is_file()]
    return sorted(ready, key=lambda p: (p.name[:16], (p / 'manifest.json').lstat().st_mtime_ns, p.name))


def next_limit(destination):
    ledger = destination / POLICY_DIR
    if ledger.is_symlink() or (ledger.exists() and not ledger.is_dir()):
        raise ValueError('Invalid retention directory.')
    return NORMAL_LIMIT if ledger.exists() else FIRST_LIMIT


def claim_limit(destination, target):
    """Called under the backup lock. A crash forfeits unused allowance."""
    limit = next_limit(destination)
    ledger = destination / POLICY_DIR
    ledger.mkdir(mode=0o700, exist_ok=True)
    try:
        (ledger / target).touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        return 0
    return limit


def checked_candidates(ready, free, required, limit, *, mandatory):
    """Verify the protected copies and the whole proposed batch before deletion."""
    if len(ready) <= MIN_READY_BACKUPS or limit == 0:
        if mandatory:
            raise ValueError('Cannot free space within retention safeguards.')
        return [], free
    for folder in ready[-MIN_READY_BACKUPS:]:
        verified_backup_bytes(folder)
    candidates = []
    projected = free
    for folder in ready[:-MIN_READY_BACKUPS][:limit]:
        projected += verified_backup_bytes(folder)
        candidates.append(folder)
        if projected >= required:
            break
    if mandatory and projected < required:
        raise ValueError('Older checked backups cannot provide enough space.')
    return candidates, projected


def checked_usage(path):
    usage = shutil.disk_usage(path)
    if not 0 <= usage.free <= usage.total or not usage.total:
        raise ValueError('Invalid volume statistics.')
    return usage


def reserve_plan(destination, newest, usage, limit):
    target = (usage.total * 15 + 99) // 100
    if usage.free * 100 >= usage.total * 10 or limit == 0:
        return [], usage.free, target
    ready = completed_backups(destination)
    # A clock adjustment must never put the just-restored snapshot in the batch.
    ready.remove(newest)
    verified_backup_bytes(newest)
    candidates, projected = checked_candidates(ready, usage.free, target, limit, mandatory=False)
    return candidates, projected, target


def prune_checked(destination, candidates, required):
    removed = 0
    for folder in candidates:
        if checked_usage(destination).free >= required:
            break
        verified_backup_bytes(folder)
        shutil.rmtree(folder)
        removed += 1
        print(f'Pruned checked release backup {folder.name}', flush=True)
    return removed


def ensure_backup_space(destination, required, prune, limit):
    free = checked_usage(destination).free
    if free >= required:
        return 0
    if not prune:
        raise ValueError('Insufficient free space for checked backup.')
    candidates, _ = checked_candidates(completed_backups(destination), free, required, limit, mandatory=True)
    removed = prune_checked(destination, candidates, required)
    if checked_usage(destination).free < required:
        raise ValueError('Insufficient free space after pruning checked backups.')
    return removed


# Exact release targets. Never select by PR order, relative position or user input.
MAJOR_RECOVERY = (
    'd1cf8c1bef0d05fdcf8e47dd0dd26c249f773fb3',
    '9973df27eea3550e7fd2108496888d981c4cc012',
    '0891db4f1996802e678ed49b94817096fb70cab6',
)
HKT = timezone(timedelta(hours=8))


def _tree(folder):
    """Pin every retained file, including files beside an unchanged marker."""
    digest = hashlib.sha256()
    device = folder.parent.stat().st_dev

    def visit(path):
        info = path.lstat()
        directory = stat.S_ISDIR(info.st_mode)
        if (info.st_dev != device or (directory and path.is_mount())
                or not (directory or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1))):
            raise ValueError('Unexpected entry in rotation.')
        digest.update(repr((path.parts, info.st_dev, info.st_ino, info.st_ctime_ns,
                            info.st_mtime_ns, info.st_size, info.st_mode,
                            info.st_nlink, info.st_blocks)).encode())
        if directory:
            for child in sorted(path.iterdir()):
                visit(child)

    visit(folder)
    return digest.digest()


def weekly_plan(destination, newest, now, limit):
    """Pinned restore points plus five newest and one per populated HK week."""
    if (type(limit) is not int or not 0 <= limit <= FIRST_LIMIT or now.tzinfo is None
            or destination.resolve(strict=True) != destination or destination.is_mount()):
        raise ValueError('Invalid rotation budget or time.')
    now = now.astimezone(HKT)
    month = now.month - 1 or 12
    year = now.year - int(month == 12)
    since = now.replace(year=year, month=month, day=min(now.day, monthrange(year, month)[1]))
    ready = completed_backups(destination)
    if (set(destination.iterdir()) - set(ready) - {destination / POLICY_DIR}
            or not ready or newest != ready[-1]):
        raise ValueError('Unreconciled backup inventory.')
    weekly, major, pins = {}, {}, {}
    def unique(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError('Duplicate backup metadata.')
        return dict(pairs)
    previous = None
    for folder in ready:
        marker = folder / 'manifest.json'
        if marker.is_symlink() or marker.stat().st_nlink != 1:
            raise ValueError('Untrusted marker.')
        raw = marker.read_bytes()
        header = json.loads(raw, object_pairs_hook=unique)
        stamp = datetime.fromisoformat(header['completed_at'])
        started = datetime.fromisoformat(header['started_at'])
        if (header['ready'] is not True or stamp.tzinfo is None or started.tzinfo is None
                or not started <= stamp <= now
                or not 0 <= (started - datetime.strptime(folder.name[:16], '%Y%m%dT%H%M%SZ')
                             .replace(tzinfo=timezone.utc)).total_seconds() < 2
                or (previous is not None and stamp <= previous)):
            raise ValueError('Unordered or invalid completion.')
        previous = stamp
        if stamp >= since:
            day = stamp.astimezone(HKT).date()
            weekly[day - timedelta(days=day.weekday())] = folder
        target = header['target_sha']
        if target in MAJOR_RECOVERY:
            if target in major:
                raise ValueError('Ambiguous recovery point.')
            major[target] = folder
        pins[folder] = (_tree(folder), hashlib.sha256(raw).digest())
    keep = set(ready[-5:]).union(weekly.values(), major.values())
    if set(major) != set(MAJOR_RECOVERY) or len(MAJOR_RECOVERY) > 3:
        # A new or incomplete volume cannot prove which historical points exist.
        return [], pins
    return [p for p in ready if p not in keep][:limit], pins


def rotate_verified(destination, newest, limit, *, guard=None):
    """Only after restore, under the existing writer lock and consumed allowance."""
    now = datetime.now(HKT)
    targets, expected = weekly_plan(destination, newest, now, limit)
    if not targets:
        return 0
    claims = _tree(destination / POLICY_DIR)
    for path in expected:
        verified_backup_bytes(path)
    for i, path in enumerate(targets):
        if not shutil.rmtree.avoids_symlink_attacks:
            raise ValueError('Unsafe removal environment.')
        if guard is not None:
            guard()
        verified_backup_bytes(path)
        remaining, live = weekly_plan(destination, newest, now, limit - i)
        if live != expected or remaining != targets[i:] or _tree(destination / POLICY_DIR) != claims:
            raise ValueError('Backup selection changed.')
        shutil.rmtree(path)
        del expected[path]
    if weekly_plan(destination, newest, now, 0)[1] != expected or _tree(destination / POLICY_DIR) != claims:
        raise ValueError('Cannot reconcile rotation.')
    return len(targets)


def rotate_retained(root, target, manifest, guard):
    """Post-health only. Never prune a comparison or claim a second allowance."""
    if not re.fullmatch('[0-9a-f]{40}', target) or not re.fullmatch('[0-9a-f]{64}', manifest):
        raise ValueError('Invalid retained release.')
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        destination = root / 'release_backups'
        if destination.resolve(strict=True) != destination or destination.is_mount():
            raise ValueError('Invalid release root.')
        newest = completed_backups(destination)[-1]
        verified_backup_bytes(newest)
        raw = (newest / 'manifest.json').read_bytes()
        header = json.loads(raw)
        if (hashlib.sha256(raw).hexdigest() != manifest or header['target_sha'] != target
                or not re.fullmatch('[0-9a-f]{64}', header['observation'])):
            raise ValueError('Missing retained release.')
        guard()
        limit = claim_limit(destination, target)
        return rotate_verified(destination, newest, limit, guard=guard) if limit else 0
    finally:
        os.close(fd)


def backup(root, target, *, environ=None, prune_if_needed=False, maintain_reserve=False, observation=None,
           rotate=False):
    if rotate and not maintain_reserve:
        raise ValueError('Rotation requires a release allowance.')
    if observation is not None and (not re.fullmatch('[0-9a-f]{64}', observation)
                                    or prune_if_needed or maintain_reserve):
        raise ValueError('Invalid observation backup scope.')
    if maintain_reserve and not prune_if_needed:
        raise ValueError('Reserve maintenance requires explicit pruning approval.')
    root = Path(root).resolve(strict=True)
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _backup_locked(root, target, environ, prune_if_needed, maintain_reserve, observation, rotate)
    finally:
        os.close(directory)


# This file is executed standalone against the previous image. Never import its
# application modules or copy private pages into a partial or finished backup.
INBOX = 'private_helper_inbox.sqlite3'
INBOX_SCHEMA = ('CREATE TABLE private_helper_case_v1 (notice INTEGER PRIMARY KEY, '
                'submitted REAL NOT NULL, sender INTEGER NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL)')


def copy_store(source, copied, relative):
    source.execute('PRAGMA trusted_schema=OFF')
    source.execute('BEGIN')
    if relative == Path(INBOX):
        if (source.execute('SELECT sql FROM sqlite_master').fetchall() != [(INBOX_SCHEMA,)]
                or source.execute('PRAGMA quick_check').fetchall() != [('ok',)]):
            raise ValueError('Unexpected private inbox structure or integrity.')
        copied.execute(INBOX_SCHEMA)
    else:
        if source.execute("SELECT 1 FROM sqlite_master WHERE name='private_helper_case_v1'").fetchone():
            raise ValueError('Private inbox found outside its expected location.')
        source.backup(copied)


def _comparison_reserve(destination, files, copies, *, floor=0):
    # SQLite's online copy includes committed pages still in WAL. Re-read
    # both sizes, including after copying, without checkpointing active DBs.
    size = 0
    for path in files:
        wal = path.with_name(path.name + '-wal')
        if wal.is_symlink() or path.is_symlink():
            raise ValueError('Unexpected comparison source link.')
        try:
            size += wal.stat().st_size
        except FileNotFoundError:
            pass
        size += path.stat().st_size
    budget = max(floor, 2 * size + 1024 * 1024)
    usage = checked_usage(destination)
    if usage.free < copies * budget + (usage.total * 15 + 99) // 100:
        raise ValueError('Observation would consume the release reserve.')
    return budget


def _backup_locked(root, target, environ, prune_if_needed, maintain_reserve, observation=None, rotate=False):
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
            if path.lstat().st_nlink != 1:
                raise ValueError('Hard link in runtime directory; backup needs review.')
            if name.startswith(INBOX) and not (parent == root and
                    name in (INBOX, INBOX+'-journal', INBOX+'-wal', INBOX+'-shm')):
                raise ValueError('Unexpected private inbox copy.')
            if name.startswith('.env') or name.endswith(('-wal', '-shm', '-journal', '.tmp')):
                continue
            files.append(path)
    if not files:
        raise ValueError('Runtime is empty; refusing an empty backup.')
    required = 2 * sum(p.stat().st_size for p in files) + 1024 * 1024
    if observation is not None:
        # Do not mint a release restore point or consume normal retention.
        # Reserve room for the next full backup *and* the normal free-space
        # target. No retries over an unreconciled or partial shadow copy.
        required = _comparison_reserve(destination, files, 2, floor=required)
        destination = destination / OBSERVATION_DIR
        destination.mkdir(mode=0o700, exist_ok=False)
    limit = claim_limit(destination, target) if maintain_reserve else None
    # Never fall through to the old oldest-first rule on a rotating volume.
    removed = 0 if observation is not None else ensure_backup_space(destination, required,
                                                                    prune_if_needed and not rotate, limit)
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
                    copy_store(source, copied, relative)
                    copied.execute('PRAGMA journal_mode=DELETE')
                    if copied.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                        raise ValueError('SQLite backup integrity check failed.')
                # Reopen into an isolated in-memory restore, never the live store.
                with closing(sqlite3.connect(output.as_uri() + '?mode=ro', uri=True)) as copied, closing(sqlite3.connect(':memory:')) as restored:
                    copied.backup(restored)
                    if relative == Path(INBOX):
                        if (restored.execute('SELECT sql FROM sqlite_master').fetchall() != [(INBOX_SCHEMA,)]
                                or restored.execute('SELECT count(*) FROM private_helper_case_v1').fetchone() != (0,)):
                            raise ValueError('Private backup must contain empty schema only.')
                        manifest['schema_only'] = [INBOX]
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
        if observation is not None:
            manifest['observation'] = observation
        manifest.update(ready=True, pruned_backups=removed, completed_at=datetime.now(timezone.utc).isoformat())
        marker = folder / 'manifest.json'
        pending = marker if observation is None else folder / '.pending'
        pending.write_text(json.dumps(manifest, indent=2))
        pending.chmod(0o600)
        if observation is not None:
            captured = sum((folder / 'stores' / entry['path']).stat().st_size for entry in manifest['files'])
            _comparison_reserve(destination, files, 1, floor=max(required, 2 * captured + 1024 * 1024))
            pending.replace(marker)
    except Exception:
        # Partial files remain private for diagnostics, without a ready marker.
        raise RuntimeError('Backup incomplete; deployment must stop.') from None

    # Extra pruning is allowed only after the new backup and restore succeeded.
    extra = 0
    if rotate and limit:
        extra = rotate_verified(destination, folder, limit)
    elif maintain_reserve and not rotate:
        candidates, _, required = reserve_plan(destination, folder, checked_usage(destination),
                                               limit - removed)
        extra = prune_checked(destination, candidates, required)
    return folder, dict(manifest, reserve_pruned=extra, prune_limit=limit)


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('target')
    parser.add_argument('--prune-if-needed', action='store_true')
    parser.add_argument('--maintain-reserve', action='store_true')
    args = parser.parse_args()
    folder, result = backup(os.getenv('DRINK_DATA_DIR') or '/data', args.target, prune_if_needed=args.prune_if_needed,
                            maintain_reserve=args.maintain_reserve, rotate=args.maintain_reserve)
    usage = checked_usage(folder)
    for item in result['files']:
        if item['path'] == 'squad_plans.json':
            print('checked_plans=' + item['sha256'])
    print(json.dumps(dict(backup_ready=True, target_sha=result['target_sha'],
                         backup_id=folder.name, stores=len(result['files']),
                         consistency=result['consistency'], pruned_backups=result['pruned_backups'] + result['reserve_pruned'],
                         space_pruned=result['pruned_backups'], reserve_pruned=result['reserve_pruned'],
                         prune_limit=result['prune_limit'], free_bytes=usage.free, total_bytes=usage.total,
                         below_trigger=usage.free * 100 < usage.total * 10, restore_check='passed')))
