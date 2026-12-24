"""Offline transfer of quiescent release snapshots between trusted private directories.

Supply both pins independently of the copy. No transport, pruning, live activation
or cross-store consistency guarantee. Only a completed, named snapshot is usable.
"""
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile

from scripts.backup_runtime import BACKUP_NAME, verified_backup_bytes


def _directory(path):
    # macOS aliases /tmp and /var even for tempfile.gettempdir().
    absolute = path.absolute()
    for part in (absolute, *absolute.parents):
        if sys.platform == 'darwin' and str(part) in ('/tmp', '/var'):
            break
        if part.is_symlink():
            raise ValueError('Linked directories are not allowed.')
    if '..' in path.parts or not path.is_dir():
        raise ValueError('An existing directory is required.')
    return path.resolve(strict=True)


def _private(folder):
    info = _directory(folder).stat()
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('Private directory must be owned by this user with mode 0700.')


def _checked(folder, target, digest):
    marker = folder / 'manifest.json'
    if marker.is_symlink() or not marker.is_file() or marker.stat().st_nlink != 1:
        raise ValueError('Missing or invalid release manifest.')
    data = marker.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError('Manifest pin mismatch.')
    manifest = json.loads(data)
    if manifest.get('target_sha') != target:
        raise ValueError('Release pin mismatch.')
    verified_backup_bytes(folder)
    # The writer tolerates legacy SQLite sidecars for retention. Transfer never does.
    files = [Path('stores') / item['path'] for item in manifest['files']]
    if any(any(part.startswith('.env') for part in path.parts)
           or path.name.endswith(('-shm', '-wal', '-journal', '.tmp')) for path in files):
        raise ValueError('Unexpected runtime sidecar or environment file.')
    files.append(Path('manifest.json'))
    if {p.relative_to(folder) for p in folder.rglob('*') if p.is_file()} != set(files):
        raise ValueError('Unlisted release file.')
    return files


def _publish(staged, final):
    # os.rename can replace an empty directory created after the existence check.
    libc = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(staged), os.fsencode(final)
    if sys.platform == 'darwin':
        result = libc.renamex_np(src, dst, 4)  # RENAME_EXCL
    elif sys.platform == 'linux' and hasattr(libc, 'renameat2'):
        result = libc.renameat2(-100, src, -100, dst, 1)  # AT_FDCWD, RENAME_NOREPLACE
    else:
        raise OSError('Exclusive directory rename unavailable.')
    if result:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _sync_dir(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _transfer(source, final, target, digest, *, replica):
    if (not BACKUP_NAME.fullmatch(source.name) or not re.fullmatch('[a-f0-9]{40}', target)
            or not re.fullmatch('[a-f0-9]{64}', digest)):
        raise ValueError('Expected a complete snapshot name and both full pins.')
    root = _directory(source)
    parent = _directory(final.parent)
    _private(parent)
    project = Path(__file__).resolve().parents[1]
    for path in (root, parent / final.name):
        if path.is_relative_to('/data') or path.is_relative_to(project):
            raise ValueError('Offline paths required.')
    # A new child also invalidates an unrelated backup's exact inventory.
    for ancestor in (parent, *parent.parents):
        if BACKUP_NAME.fullmatch(ancestor.name) or ancestor.name.startswith('.partial-'):
            raise ValueError('Destination within a release snapshot.')
    if parent.is_relative_to(root) or (parent / final.name) == root:
        raise ValueError('Transfer cannot target its own source.')
    files = _checked(source, target, digest)
    if os.path.lexists(final):
        if not replica:
            raise FileExistsError('Restore requires a fresh destination.')
        _private(final)
        _checked(final, target, digest)
        _sync_dir(parent)
        return final

    with tempfile.TemporaryDirectory(prefix='.partial-', dir=parent) as tmp:
        staged = Path(tmp) / 'snapshot'
        staged.mkdir(mode=0o700)
        for relative in files:
            out = staged / relative
            out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with (source / relative).open('rb') as incoming, out.open('xb') as copied:
                os.fchmod(copied.fileno(), 0o600)
                shutil.copyfileobj(incoming, copied)
                copied.flush()
                os.fsync(copied.fileno())
        _checked(staged, target, digest)
        for directory, _, _ in os.walk(staged, topdown=False):
            os.chmod(directory, 0o700)
            _sync_dir(directory)
        try:
            _publish(staged if replica else staged / 'stores', final)
        except FileExistsError:
            if not replica:
                raise
            _private(final)
            _checked(final, target, digest)
        _sync_dir(parent)
    return final


def replicate(source: Path, vault: Path, *, target_sha: str, manifest_sha256: str) -> Path:
    """Publish once, or verify the existing same-name snapshot against both pins."""
    return _transfer(source, vault / source.name, target_sha, manifest_sha256, replica=True)


def restore(snapshot: Path, destination: Path, *, target_sha: str, manifest_sha256: str) -> Path:
    """Recover only checked stores to a new directory, never over existing data."""
    return _transfer(snapshot, destination, target_sha, manifest_sha256, replica=False)


def main(argv=None):
    """Operate on private, pre-provisioned offline directories only."""
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('replicate', 'restore'))
    parser.add_argument('snapshot', type=Path, help='Complete offline backup folder')
    parser.add_argument('destination', type=Path, help='Private vault or fresh restore directory')
    parser.add_argument('--target-sha', required=True)
    parser.add_argument('--manifest-sha256', required=True)
    args = parser.parse_args(argv)
    try:
        operation = replicate if args.action == 'replicate' else restore
        operation(args.snapshot, args.destination, target_sha=args.target_sha,
                  manifest_sha256=args.manifest_sha256)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError, OverflowError):
        parser.exit(1, 'Copy not confirmed. Stop and reconcile before proceeding.\n')
    print(json.dumps({'offline_copy_verified': True, 'action': args.action, 'activation': False}))


if __name__ == '__main__':
    main()
