"""Run the single-file writer as used in the release and post-health controller."""
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import backup_runtime as backup


class Rotation(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.dest = self.root / 'release_backups'
        (self.root/'state.json').write_text('{"latest": 5}')
        self.now = datetime.now(backup.HKT)
        self.old = []
        for i in range(13):
            target = backup.MAJOR_RECOVERY[i] if i < 3 else 'a'*40
            folder, _ = backup.backup(self.root, target, environ={})
            stamp = self.now - timedelta(days=(60-i if i < 4 else 10 if i == 4 else 0),
                                         seconds=14-i)
            prefix = stamp.astimezone(backup.timezone.utc).strftime('%Y%m%dT%H%M%SZ-')
            folder = folder.rename(self.dest/(prefix + folder.name.split('-')[-1]))
            marker = folder/'manifest.json'
            data = json.loads(marker.read_bytes())
            data.update(completed_at=stamp.isoformat(), started_at=stamp.isoformat())
            marker.write_text(json.dumps(data))
            self.old.append(folder)
        (self.dest/backup.POLICY_DIR).mkdir()

    def run_cli(self):
        raw = Path(backup.__file__).read_text()
        result = subprocess.run([sys.executable, '-B', '-c', raw, 'b'*40,
                                 '--prune-if-needed', '--maintain-reserve'],
                                capture_output=True, check=True, text=True,
                                env={'DRINK_DATA_DIR': str(self.root)}, timeout=8)
        return json.loads(result.stdout.splitlines()[-1])

    def test_cli_limits_and_replay(self):
        self.assertEqual(self.run_cli()['reserve_pruned'], 3)
        self.assertTrue(all(p.exists() for p in self.old[:3] + self.old[9:] + [self.old[4]]))
        self.assertFalse(self.old[3].exists())
        self.assertEqual(self.run_cli()['reserve_pruned'], 0)

    def test_missing_or_duplicate_major_does_not_fall_back_to_oldest(self):
        with patch.object(backup,'MAJOR_RECOVERY', ('f'*40,)):
            self.assertEqual(backup.weekly_plan(self.dest, self.old[-1], self.now, 3)[0], [])
        with patch.object(backup,'MAJOR_RECOVERY', ('a'*40,)), self.assertRaises(ValueError):
            backup.weekly_plan(self.dest, self.old[-1], self.now, 3)

    def test_dynamic_week_and_month(self):
        # ISO Sunday UTC becomes Monday in Hong Kong. Include the partial
        # first week only from the clamped local calendar boundary.
        now = datetime(2028,3,31,12,tzinfo=backup.HKT)
        stamps = [now-timedelta(days=d) for d in (46,45,44,32,31,25,24,18,15,8,4,3,2)]
        for i, (p, stamp) in enumerate(zip(self.old, stamps)):
            p = p.rename(self.dest/(stamp.astimezone(backup.timezone.utc).strftime('%Y%m%dT%H%M%SZ-')
                                    + p.name.split('-')[1]))
            self.old[i] = p
            marker = p/'manifest.json'
            header = json.loads(marker.read_bytes())
            header['completed_at'] = stamp.astimezone(backup.timezone.utc).isoformat()
            header['started_at'] = header['completed_at']
            marker.write_text(json.dumps(header))
        targets, _ = backup.weekly_plan(self.dest,self.old[-1],now,8)
        self.assertEqual(targets,[self.old[3],self.old[5],self.old[7]])

    def test_bad_candidate_or_protected_copy_never_pruned(self):
        for p in (self.old[0],self.old[3],self.old[4],self.old[-1]):
            item = p/'stores/state.json'
            saved = item.read_bytes()
            item.write_bytes(b'bad')
            with self.assertRaises(ValueError):
                backup.rotate_verified(self.dest,self.old[-1],3)
            item.write_bytes(saved)
            self.assertTrue(all(folder.exists() for folder in self.old))

    def test_short_space_never_prunes_before_restore(self):
        with patch.object(backup,'checked_usage',return_value=SimpleNamespace(total=10**9,free=1)):
            with self.assertRaises(ValueError):
                backup.backup(self.root,'b'*40,environ={},prune_if_needed=True,maintain_reserve=True,rotate=True)
        self.assertTrue(all(p.exists() for p in self.old))

    def test_partial_and_clock_reversal_block(self):
        partial = self.dest/'pending'
        partial.mkdir()
        with self.assertRaises(ValueError):
            backup.rotate_verified(self.dest,self.old[-1],3)
        partial.rmdir()
        with self.assertRaises(ValueError):
            backup.weekly_plan(self.dest,self.old[-1],self.now-timedelta(days=1),3)

    def test_retained_release_bound_once(self):
        with patch.object(backup, 'checked_usage', return_value=SimpleNamespace(total=10**9, free=500_000_000)):
            folder, _ = backup.backup(self.root,'b'*40,environ={},observation='d'*64)
        new = folder.rename(self.dest/folder.name)
        folder.parent.rmdir()
        digest = hashlib.sha256((new/'manifest.json').read_bytes()).hexdigest()
        def rotate(tag):
            return backup.rotate_retained(self.root,'b'*40,tag,lambda: None)
        with self.assertRaises(ValueError):
            rotate('f'*64)
        self.assertEqual(rotate(digest),3)
        self.assertEqual(rotate(digest),0)

    def test_stale_guard_stops_during_rotation(self):
        checks = iter([True,False])
        def guard():
            if not next(checks):
                raise ValueError
        with self.assertRaises(ValueError):
            backup.rotate_verified(self.dest, self.old[-1], 3, guard=guard)
        self.assertEqual(sum(not p.exists() for p in self.old),1)

    def drift(self, index, limit=3):
        original = backup.shutil.rmtree
        def mutate(path):
            original(path)
            item = self.old[index]/'stores/state.json'
            item.write_bytes(b'{"latest": 7}')
        mutate.avoids_symlink_attacks = original.avoids_symlink_attacks
        with patch.object(backup.shutil, 'rmtree', mutate), self.assertRaisesRegex(ValueError, 'changed|reconcile'):
            backup.rotate_verified(self.dest, self.old[-1], limit)
        self.assertEqual([i for i,p in enumerate(self.old) if not p.exists()], [3])

    def test_critical_store_drift_stops_next_removal(self):
        self.drift(0)

    def test_later_store_drift_stops_next_removal(self):
        self.drift(7)

    def test_last_removal_requires_final_inventory(self):
        self.drift(0, 1)
