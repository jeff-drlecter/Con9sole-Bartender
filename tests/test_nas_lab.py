"""Only small local fixtures. No Docker, NAS, live bot or host mutation."""
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zlib

from scripts.nas_lab import benchmark, recovery, run


class NasLabTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.parent = Path(temp.name).resolve()

    def test_rollback_keeps_commit_and_partial_wal_retries_once(self):
        report = recovery.replay(self.parent, lambda: None)
        self.assertEqual(report['snapshot'], 100)
        self.assertEqual(report['committed'], 101)
        self.assertEqual(report['rollback_count'], 1)
        self.assertEqual(report['partial'], [101] * 5 + [102])
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_stale_snapshot_or_wrong_exp_is_not_recovery(self):
        recovery._step(self.parent, 'seed', 0, 'v1 ready')
        with closing(sqlite3.connect(self.parent / 'snapshot.db')) as old:
            with self.assertRaisesRegex(RuntimeError, 'EXP'):
                recovery.check(old, 101)
            old.execute('UPDATE entries SET exp=0 WHERE id=10')
            with self.assertRaisesRegex(RuntimeError, 'EXP'):
                recovery.check(old, 100)

    def test_never_reseed_existing_files(self):
        sentinel = self.parent / 'lab.db'
        sentinel.write_bytes(b'preserve')
        with self.assertRaisesRegex(RuntimeError, 'seed'):
            recovery._step(self.parent, 'seed', 0, 'v1 ready')
        self.assertEqual(sentinel.read_bytes(), b'preserve')
        self.assertEqual(list(self.parent.iterdir()), [sentinel])

    def test_unknown_health_does_not_return(self):
        real = subprocess.run

        def fail_health(command, **kwargs):
            if command[-1] == 'recover':
                return subprocess.CompletedProcess(command, 17, 'unrelated failure\n', '')
            return real(command, **kwargs)

        with patch.object(subprocess, 'run', side_effect=fail_health) as launch:
            with self.assertRaisesRegex(RuntimeError, 'recover'):
                recovery.replay(self.parent, lambda: None)
            self.assertEqual([c.args[0][-1] for c in launch.call_args_list], ['seed', 'interrupt', 'recover'])
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_reject_nonempty_or_link_without_cleanup(self):
        existing = self.parent / 'existing'
        existing.write_text('keep')
        alias = self.parent / 'alias'
        alias.symlink_to(self.parent)
        for target in (self.parent, alias):
            with self.assertRaises(RuntimeError):
                run._empty(target)
        self.assertEqual(existing.read_text(), 'keep')
        self.assertTrue(alias.is_symlink())

    def test_require_one_independent_volume(self):
        mount = '1 2 1:2 /docker/volumes/' + 'a' * 64 + '/_data /synthetic rw - btrfs dev rw'
        self.assertEqual(run._mount([mount]), 'btrfs')
        for lines in ([], [mount, mount], [mount.replace('a' * 64, 'shared')],
                      [mount, mount.replace('/synthetic', '/synthetic/sub')], [mount.replace('btrfs', 'nfs')]):
            with self.assertRaises(RuntimeError):
                run._mount(lines)

    def test_pressure_blocks_before_work_and_cleans_scratch(self):
        with patch.object(Path, 'read_text', return_value='MemTotal: 5000000 kB\nMemAvailable: 400000 kB'):
            with patch.object(recovery, '_step') as launch, self.assertRaisesRegex(RuntimeError, 'pressure'):
                recovery.replay(self.parent, run.pressure)
            launch.assert_not_called()
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_four_synthetic_workloads_and_valid_scanlines(self):
        measurements = benchmark._round(self.parent, 3, lambda: None)
        self.assertEqual([m['task'] for m in measurements], ['join', 'rank', 'png', 'wal'])
        for report in measurements:
            self.assertEqual((report['n'], report['errors']), (3, 0))
            self.assertLessEqual(report['p50_ms'], report['p95_ms'])
            self.assertGreater(report['process_peak_kib'], 0)
        image = benchmark.png(99)
        self.assertEqual(image[:8], b'\x89PNG\r\n\x1a\n')
        self.assertEqual(len(zlib.decompress(image[41:41 + int.from_bytes(image[33:37], 'big')])),
                         360 * (1 + 960 * 3))

    def test_abort_invalid_workload_and_inconsistent_results(self):
        with self.assertRaises(RuntimeError):
            benchmark._round(self.parent, 101, lambda: None)
        with patch.object(benchmark, '_round', side_effect=[[{'signature': i}] for i in range(4)]):
            with self.assertRaisesRegex(RuntimeError, 'unstable'):
                benchmark.benchmark(self.parent, lambda: None)
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_unverified_environment_exits_before_scratch(self):
        with patch.object(run.sys, 'platform', 'unsupported'), patch.object(tempfile, 'TemporaryDirectory') as mk:
            with self.assertRaisesRegex(RuntimeError, 'isolated Linux'):
                run.run('recovery')
            mk.assert_not_called()

    def test_pair_sequence_with_in_memory_transport(self):
        import asyncio
        from scripts.nas_lab import voice

        async def start(read, *, running, machine, guild_id, revision):
            nonlocal probe
            self.assertEqual(voice.ipc._PATH.parent, self.parent)
            probe = voice.ipc._Probe(read, running, machine, revision)
            probe.close = close
            return probe

        async def close():
            nonlocal closed
            closed = True

        async def exchange(frame):
            return await probe.sample(frame)

        probe = None
        closed = False
        original = voice.ipc._PATH
        with patch.object(voice.ipc, 'start_probe', start), patch.object(voice.ipc, '_exchange', exchange):
            asyncio.run(voice._pairs(self.parent))
        self.assertTrue(closed)
        self.assertEqual(voice.ipc._PATH, original)
        self.assertEqual(list(self.parent.iterdir()), [])
