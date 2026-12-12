import fcntl
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from scripts.backup_runtime import backup, verified_backup_bytes


class RuntimeBackupTests(unittest.TestCase):
    def test_live_wal_json_readback_restore_and_no_backup_recursion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / 'stats.sqlite3'
            with sqlite3.connect(path) as db:
                db.execute('PRAGMA journal_mode=WAL')
                db.execute('CREATE TABLE receipts (id TEXT PRIMARY KEY)')
                db.execute("INSERT INTO receipts VALUES ('never-replay')")
                db.commit()
                (root / 'plans.json').write_text('{"reminders": [5]}')
                folder, manifest = backup(root, 'a' * 40, environ={})
                self.assertTrue(manifest['ready'])
                self.assertGreater(verified_backup_bytes(folder), 0)
                self.assertFalse(list((folder / 'stores').glob('stats.sqlite3-*')))
                # Legacy backups can retain the readback connection's SQLite sidecars.
                wal = folder / 'stores/stats.sqlite3-wal'
                wal.touch()
                (folder / 'stores/stats.sqlite3-shm').write_bytes(bytes(32768))
                self.assertGreater(verified_backup_bytes(folder), 0)
                wal.write_bytes(b'unverified frames')
                with self.assertRaisesRegex(ValueError, 'WAL'):
                    verified_backup_bytes(folder)
                wal.unlink()
                (folder / 'stores/stats.sqlite3-shm').unlink()
                self.assertFalse(any(f['path'].endswith('-wal') for f in manifest['files']))
                with sqlite3.connect(folder / 'stores' / 'stats.sqlite3') as restored:
                    self.assertEqual(restored.execute('SELECT id FROM receipts').fetchall(), [('never-replay',)])
                self.assertEqual(json.loads((folder / 'stores' / 'plans.json').read_text()), {'reminders': [5]})
                _, second = backup(root, 'b' * 40, environ={})
                self.assertEqual(len(manifest['files']), len(second['files']))
                self.assertEqual(db.execute('SELECT COUNT(*) FROM receipts').fetchone()[0], 1)

    def test_empty_invalid_json_external_override_or_symlink_cannot_be_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ValueError):
                backup(root, 'a' * 40, environ={})
            (root / 'plans.json').write_text('{bad')
            with self.assertRaises(RuntimeError):
                backup(root, 'a' * 40, environ={})
            self.assertFalse(list((root / 'release_backups').rglob('manifest.json')))
            with self.assertRaises(ValueError):
                backup(root, 'a' * 40, environ={'STATS_DB_PATH': '/outside/stats.sqlite3'})
            (root / 'plans.json').write_text('{}')
            (root / 'link').symlink_to(root / 'plans.json')
            with self.assertRaises(ValueError):
                backup(root, 'a' * 40, environ={})


class BackupRetentionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / 'plans.json'
        self.data.write_text('{"reminders": [5]}')
        self.destination = self.root / 'release_backups'
        self.snapshots = []
        for index in range(5):
            folder, _ = backup(self.root, 'a' * 40, environ={})
            name = f'20261101T00000{index}Z-' + folder.name.split('-')[1]
            self.snapshots.append(folder.rename(self.destination / name))
        self.required = 2 * self.data.stat().st_size + 1024 * 1024

    def space_after(self, count):
        # Emulate the filesystem crossing the threshold after exactly count deletions.
        return patch('scripts.backup_runtime.shutil.disk_usage', side_effect=lambda path:
                     SimpleNamespace(total=1_000_000_000, free=self.required - max(0, count - sum(
                         not folder.exists() for folder in self.snapshots))))

    def test_first_deployment_with_pressure_prunes_only_until_enough_then_retry_keeps_all(self):
        unknown = self.destination / 'not-a-release'
        unknown.mkdir()
        partial = self.destination / ('20260101T000000Z-' + '0' * 32)
        partial.mkdir()
        alias = self.destination / ('20260102T000000Z-' + '0' * 32)
        alias.symlink_to(self.root, target_is_directory=True)
        with self.space_after(1):
            new, result = backup(self.root, 'b' * 40, environ={}, prune_if_needed=True)
            _, retry = backup(self.root, 'b' * 40, environ={}, prune_if_needed=True)
        self.assertEqual(result['pruned_backups'], 1)
        self.assertEqual(retry['pruned_backups'], 0)
        self.assertFalse(self.snapshots[0].exists())
        self.assertTrue(all(p.exists() for p in self.snapshots[1:]))
        self.assertTrue(unknown.is_dir() and partial.is_dir() and alias.is_symlink())
        self.assertEqual((new / 'stores/plans.json').read_bytes(), self.data.read_bytes())

    def test_multiple_removals_stop_at_protected_three(self):
        sizes = [verified_backup_bytes(p) for p in self.snapshots[:2]]
        def disk_usage(_):
            shortfall = sum(size for path, size in zip(self.snapshots, sizes) if path.exists())
            return SimpleNamespace(total=1_000_000_000, free=self.required - shortfall)
        with patch('scripts.backup_runtime.shutil.disk_usage', side_effect=disk_usage):
            _, result = backup(self.root, 'b' * 40, environ={}, prune_if_needed=True)
        self.assertEqual(result['pruned_backups'], 2)
        self.assertEqual([p.exists() for p in self.snapshots], [False, False, True, True, True])

    def test_refuses_to_prune_without_flag_or_when_floor_cannot_free_enough(self):
        for opt_in in (False, True):
            with self.subTest(opt_in=opt_in), patch('scripts.backup_runtime.shutil.disk_usage',
                                                   return_value=SimpleNamespace(total=1_000_000_000, free=0)):
                with self.assertRaises(ValueError):
                    backup(self.root, 'b' * 40, environ={}, prune_if_needed=opt_in)
                self.assertTrue(all(p.exists() for p in self.snapshots))

    def test_protected_hash_mismatch_prevents_any_deletion(self):
        (self.snapshots[-1] / 'stores/plans.json').write_text('{}')
        with self.space_after(1), self.assertRaisesRegex(ValueError, 'checksum'):
            backup(self.root, 'b' * 40, environ={}, prune_if_needed=True)
        self.assertTrue(all(p.exists() for p in self.snapshots))

    def test_unexpected_file_and_symlink_in_candidate_are_never_deleted(self):
        extra = self.snapshots[0] / 'extra'
        extra.write_text('retain')
        with self.space_after(1), self.assertRaisesRegex(ValueError, 'Unexpected'):
            backup(self.root, 'b' * 40, environ={}, prune_if_needed=True)
        extra.unlink()
        extra.symlink_to(self.data)
        with self.space_after(1), self.assertRaisesRegex(ValueError, 'link'):
            backup(self.root, 'b' * 40, environ={}, prune_if_needed=True)
        self.assertTrue(all(p.exists() for p in self.snapshots))
        self.assertTrue(self.data.exists())

    def test_another_backup_cannot_prune_under_the_first_writer(self):
        descriptor = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                backup(self.root, 'b' * 40, environ={}, prune_if_needed=True)
        finally:
            os.close(descriptor)
        self.assertTrue(all(p.exists() for p in self.snapshots))
