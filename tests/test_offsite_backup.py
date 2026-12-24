from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from scripts import offsite_backup as transfer
from scripts.backup_runtime import backup


class OffsiteBackupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.vault = self.root / 'vault'
        self.vault.mkdir(mode=0o700)
        self.dest = self.root / 'recovered'
        data = self.root / 'data'
        (data / 'games').mkdir(parents=True)
        (data / 'games/plans.json').write_text('{"plans":[]}')
        with closing(sqlite3.connect(data / 'stats.db')) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('CREATE TABLE receipts (id INTEGER PRIMARY KEY)')
            db.execute('INSERT INTO receipts VALUES (11)')
            db.commit()
            self.source, _ = backup(data, 'b' * 40, environ={})
        digest = hashlib.sha256((self.source / 'manifest.json').read_bytes()).hexdigest()
        self.pins = dict(target_sha='b' * 40, manifest_sha256=digest)

    def copy(self):
        return transfer.replicate(self.source, self.vault, **self.pins)

    def test_copy_retry_and_fresh_restore_preserve_wal_receipts(self):
        snapshot = self.copy()
        inode = snapshot.stat().st_ino
        self.assertEqual(self.copy().stat().st_ino, inode)
        self.assertEqual(list(self.vault.iterdir()), [snapshot])
        self.assertEqual(transfer.restore(snapshot, self.dest, **self.pins), self.dest)
        self.assertEqual({p.name for p in self.dest.iterdir()}, {'games', 'stats.db'})
        self.assertEqual((self.dest / 'games/plans.json').read_text(), '{"plans":[]}')
        with closing(sqlite3.connect(self.dest / 'stats.db')) as db:
            self.assertEqual(db.execute('SELECT id FROM receipts').fetchall(), [(11,)])
        for root in (self.dest, snapshot):
            for path in (root, *root.rglob('*')):
                self.assertEqual(path.stat().st_mode & 0o777, 0o700 if path.is_dir() else 0o600)
        with self.assertRaises(FileExistsError):
            transfer.restore(snapshot, self.dest, **self.pins)

    def test_wrong_pins_partial_extra_and_missing_store(self):
        for key, value in [('target_sha', 'a' * 40), ('manifest_sha256', 'a' * 64),
                           ('target_sha', 'b' * 7), ('manifest_sha256', '')]:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                transfer.replicate(self.source, self.vault, **{**self.pins, key: value})
        for extra in ('stats.db-wal', 'stats.db-shm', 'extra'):
            path = self.source / 'stores' / extra
            path.touch()
            with self.assertRaises(ValueError):
                self.copy()
            path.unlink()
        (self.source / 'stores/stats.db').unlink()
        with self.assertRaises(ValueError):
            self.copy()
        (self.source / 'manifest.json').unlink()
        with self.assertRaises(ValueError):
            self.copy()
        self.assertEqual(list(self.vault.iterdir()), [])

    def test_reject_linked_paths_and_nonprivate_vault(self):
        self.vault.chmod(0o755)
        with self.assertRaises(ValueError):
            self.copy()
        self.vault.chmod(0o700)
        alias = self.root / 'alias'
        alias.symlink_to(self.vault)
        with self.assertRaises(ValueError):
            transfer.replicate(self.source, alias, **self.pins)
        path = self.source / 'stores/stats.db'
        external = path.rename(self.root / 'other')
        path.symlink_to(external)
        with self.assertRaises(ValueError):
            self.copy()
        path.unlink()
        os.link(external, path)
        with self.assertRaises(ValueError):
            self.copy()

    def test_tampered_replica_never_repaired_in_place_or_restored(self):
        snapshot = self.copy()
        for relative in ('stores/stats.db', 'manifest.json'):
            path = snapshot / relative
            original = path.read_bytes()
            path.write_bytes(original + b' ')
            with self.assertRaises(ValueError):
                self.copy()
            with self.assertRaises(ValueError):
                transfer.restore(snapshot, self.dest, **self.pins)
            self.assertFalse(self.dest.exists())
            self.assertEqual(path.read_bytes(), original + b' ')
            path.write_bytes(original)

    def test_interruption_and_silent_copy_damage_never_publish(self):
        with patch.object(transfer.shutil, 'copyfileobj', side_effect=OSError('full')):
            with self.assertRaises(OSError):
                self.copy()
        self.assertEqual(list(self.vault.iterdir()), [])
        snapshot = self.copy()
        with patch.object(transfer.shutil, 'copyfileobj', return_value=None):
            with self.assertRaises(ValueError):
                transfer.restore(snapshot, self.dest, **self.pins)
        self.assertFalse(self.dest.exists())
        self.assertFalse(list(self.root.glob('.partial-*')))

    def test_concurrent_empty_destination_is_preserved(self):
        publish = transfer._publish

        def racing_publish(staged, final):
            final.mkdir()
            publish(staged, final)

        with patch.object(transfer, '_publish', racing_publish), self.assertRaises(FileExistsError):
            transfer.restore(self.source, self.dest, **self.pins)
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_cli_private_roundtrip_and_mismatched_pin(self):
        import io
        from contextlib import redirect_stdout, redirect_stderr
        options = ['--target-sha', self.pins['target_sha'], '--manifest-sha256', self.pins['manifest_sha256']]
        with redirect_stdout(io.StringIO()) as result, redirect_stderr(io.StringIO()) as error:
            transfer.main(['replicate', str(self.source), str(self.vault), *options])
            replica = self.vault / self.source.name
            transfer.main(['restore', str(replica), str(self.dest), *options])
            self.assertEqual((self.dest / 'games/plans.json').read_bytes(), b'{"plans":[]}')
            with self.assertRaises(SystemExit) as caught:
                transfer.main(['replicate', str(self.source), str(self.vault), *options[:-1], '0' * 64])
            self.assertEqual(caught.exception.code, 1)
        self.assertEqual(result.getvalue().count('"activation": false'), 2)
        self.assertNotIn(str(self.source), error.getvalue())

    def test_repeated_transfer_requires_private_existing_replica(self):
        snapshot = self.copy()
        snapshot.chmod(0o755)
        with self.assertRaises(ValueError):
            self.copy()

    def test_never_add_to_an_unrelated_backup_or_a_nested_store(self):
        from scripts.backup_runtime import verified_backup_bytes
        other, _ = backup(self.root / 'data', 'c' * 40, environ={})
        other_after = verified_backup_bytes(other)
        for parent in (other, other / 'stores', other / 'stores/games'):
            parent.chmod(0o700)
            with self.subTest(parent=parent), patch.object(transfer.tempfile, 'TemporaryDirectory') as stage:
                with self.assertRaises(ValueError):
                    transfer.replicate(self.source, parent, **self.pins)
                with self.assertRaises(ValueError):
                    transfer.restore(self.source, parent / 'recovery', **self.pins)
                stage.assert_not_called()
                self.assertEqual(verified_backup_bytes(other), other_after)

    def test_library_restore_also_requires_private_parent(self):
        parent = self.root / 'shared'
        parent.mkdir()
        parent.chmod(0o755)
        with self.assertRaises(ValueError):
            transfer.restore(self.source, parent / 'recovery', **self.pins)
        self.assertEqual(list(parent.iterdir()), [])
