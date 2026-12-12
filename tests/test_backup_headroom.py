import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts.backup_headroom import preview
from scripts.backup_runtime import backup, verified_backup_bytes


class Preview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.directory = self.root / "release_backups"
        self.source = self.root / "fixture.json"
        self.source.write_text('{"synthetic":true}')
        self.ready = []

    def seed(self, count):
        for i in range(count):
            path, _ = backup(self.root, "a"*40, environ={})
            self.ready.append(path.rename(self.directory / (f"20261210T0000{i:02d}Z-" + path.name.split("-")[1])))

    def snapshot(self):
        return {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def test_cap_floor_partial_and_unchanged_files(self):
        for count in (5, 8):
            with self.subTest(count=count):
                self.seed(count - len(self.ready))
                partial = self.directory / ("20250101T000000Z-" + "f"*32)
                partial.mkdir(exist_ok=True)
                before = self.snapshot()
                usage = SimpleNamespace(total=1_000_000_000, free=30_000_000)
                with patch("scripts.backup_runtime.shutil.disk_usage", return_value=usage):
                    result = preview(self.directory)
                self.assertEqual(result["proposed_count"], min(8, count - 4))
                self.assertTrue(result["estimated_below_trigger"])
                self.assertGreaterEqual(result["remaining_markers"], 4)
                self.assertTrue(partial.is_dir())
                self.assertEqual(self.snapshot(), before)

    def test_strict_trigger_and_target(self):
        self.seed(7)
        size = verified_backup_bytes(self.ready[0])
        for free, expected in [(size, 0), (size - 1, 1)]:
            with patch("scripts.backup_runtime.shutil.disk_usage",
                       return_value=SimpleNamespace(total=10*size, free=free)):
                self.assertEqual(preview(self.directory)["proposed_count"], expected)

    def test_corruption_in_candidate_or_protected_snapshot_stops_preview(self):
        self.seed(7)
        for path in (self.ready[1], self.ready[-1]):
            file = path / "stores/fixture.json"
            file.write_text("{}")
            before = self.snapshot()
            with patch("scripts.backup_runtime.shutil.disk_usage",
                       return_value=SimpleNamespace(total=1_000_000_000, free=0)):
                with self.assertRaisesRegex(ValueError, "checksum"):
                    preview(self.directory)
            self.assertEqual(self.snapshot(), before)
            file.write_bytes(self.source.read_bytes())

    def test_cli_requires_explicit_directory_and_outputs_aggregates_only(self):
        self.seed(5)
        before = self.snapshot()
        cmd = [sys.executable, "-m", "scripts.backup_headroom"]
        self.assertNotEqual(subprocess.run(cmd, capture_output=True).returncode, 0)
        result = subprocess.run([*cmd, str(self.directory)], capture_output=True, text=True, check=True)
        self.assertTrue(json.loads(result.stdout)["preview_only"])
        self.assertNotIn("fixture", result.stdout)
        self.assertNotIn(str(self.root), result.stdout)
        self.assertEqual(self.snapshot(), before)

    def deploy(self, target="b"):
        return backup(self.root, target*40, environ={}, prune_if_needed=True, maintain_reserve=True)

    def pressure(self, free=30_000_000, gain=0):
        def usage(_):
            removed = sum(not p.exists() for p in self.ready)
            return SimpleNamespace(total=1_000_000_000, free=free + removed*gain)
        return patch("scripts.backup_runtime.shutil.disk_usage", side_effect=usage)

    def test_initial_and_later_limits_apply_to_the_oldest_only_and_retry_cannot_spend(self):
        self.seed(16)
        partial = self.directory / ("20250101T000000Z-" + "f"*32)
        partial.mkdir()
        with self.pressure():
            self.assertEqual(preview(self.directory)["proposed_count"], 8)
            new, first = self.deploy()
            self.assertEqual((first["prune_limit"], first["reserve_pruned"]), (8, 8))
            self.assertEqual(preview(self.directory)["limit"], 3)
            _, retry = self.deploy()
            self.assertEqual((retry["prune_limit"], retry["reserve_pruned"]), (0, 0))
            _, later = self.deploy("c")
            self.assertEqual((later["prune_limit"], later["reserve_pruned"]), (3, 3))
        self.assertEqual([p.exists() for p in self.ready], [False]*11 + [True]*5)
        self.assertTrue(partial.is_dir())
        verified_backup_bytes(new)

    def test_necessary_removal_counts_against_eight_and_protected_backups_survive(self):
        self.seed(11)
        required = 2*self.source.stat().st_size + 1024*1024
        with self.pressure(free=required-1, gain=1_000_000):
            new, result = self.deploy()
        self.assertEqual((result["pruned_backups"], result["reserve_pruned"]), (1, 7))
        self.assertEqual([p.exists() for p in self.ready], [False]*8 + [True]*3)
        verified_backup_bytes(new)

    def test_invalid_statistics_abort_before_mandatory_or_reserve_deletion(self):
        self.seed(11)
        low = SimpleNamespace(total=1_000_000_000, free=30_000_000)
        short = SimpleNamespace(total=low.total, free=1024*1024)
        bad = SimpleNamespace(total=0, free=0)
        for target, readings in [("b", [bad]), ("c", [short, bad]), ("d", [low, low, bad]),
                                 ("e", [SimpleNamespace(total=10, free=11)])]:
            with self.subTest(target=target), patch("scripts.backup_runtime.shutil.disk_usage",
                                                    side_effect=readings):
                with self.assertRaisesRegex(ValueError, "Invalid volume"):
                    self.deploy(target)
                self.assertTrue(all(p.exists() for p in self.ready))

    def test_invalid_statistics_mid_batch_stop_before_second_removal(self):
        self.seed(11)
        low = SimpleNamespace(total=1_000_000_000, free=30_000_000)
        bad = SimpleNamespace(total=0, free=0)
        with patch("scripts.backup_runtime.shutil.disk_usage", side_effect=[low, low, low, bad]):
            with self.assertRaisesRegex(ValueError, "Invalid volume"):
                self.deploy()
        self.assertEqual([p.exists() for p in self.ready], [False] + [True]*10)
        with self.pressure():
            _, retry = self.deploy()
            self.assertEqual(retry["prune_limit"], 0)

    def test_reserve_stops_at_actual_target_and_preserves_floor(self):
        self.seed(6)
        with self.pressure(free=100_000_000):
            _, result = self.deploy()
            self.assertEqual(result["reserve_pruned"], 0)
        with self.pressure(gain=120_000_000):
            _, result = self.deploy("c")
            self.assertEqual(result["reserve_pruned"], 1)
        self.assertFalse(self.ready[0].exists())
        self.assertTrue(all(p.exists() for p in self.ready[1:]))

    def test_reserve_checks_entire_batch_and_aborts_on_bad_second_checksum(self):
        self.seed(8)
        (self.ready[1] / "stores/fixture.json").write_text("{}")
        with self.pressure(), self.assertRaisesRegex(ValueError, "checksum"):
            self.deploy()
        self.assertTrue(all(p.exists() for p in self.ready))

    def test_bad_capture_does_not_start_reserve_and_no_pruning_on_retry(self):
        self.seed(9)
        self.source.write_text("{")
        with self.pressure():
            with self.assertRaises(RuntimeError):
                self.deploy()
            self.source.write_text("{}")
            _, result = self.deploy()
            self.assertEqual(result["reserve_pruned"], 0)
        self.assertTrue(all(p.exists() for p in self.ready))

    def test_failure_when_required_space_exceeds_budget_is_non_destructive(self):
        self.seed(14)
        insufficient = sum(verified_backup_bytes(p) for p in self.ready[:8]) + 1
        required = 2*self.source.stat().st_size + 1024*1024
        with self.pressure(free=required-insufficient), self.assertRaises(ValueError):
            self.deploy()
        self.assertTrue(all(p.exists() for p in self.ready))

    def test_policy_directory_may_not_be_a_link_and_both_flags_required(self):
        self.seed(6)
        with self.assertRaises(ValueError):
            backup(self.root, "c"*40, environ={}, maintain_reserve=True)
        (self.directory / ".retention-v1").symlink_to(self.root, target_is_directory=True)
        with self.pressure(), self.assertRaises(ValueError):
            self.deploy()
        self.assertTrue(all(p.exists() for p in self.ready))

    def test_workflow_inline_backup_reports_restore_and_total_without_importing_checkout(self):
        root = Path(__file__).resolve().parents[1]
        workflow = (root / ".github/workflows/fly-deploy.yml").read_text()
        flags = workflow.split('$backup_command $GITHUB_SHA ', 1)[1].split('"', 1)[0].split()
        self.assertEqual(flags, ["--prune-if-needed", "--maintain-reserve"])
        source = (root / "scripts/backup_runtime.py").read_text()
        result = subprocess.run([sys.executable, "-c", source, "d"*40, *flags],
                                env={"DRINK_DATA_DIR": str(self.root), "PATH": os.environ["PATH"]},
                                cwd=self.root, text=True, capture_output=True, check=True)
        row = json.loads(result.stdout.splitlines()[-1])
        self.assertEqual((row["restore_check"], row["prune_limit"]), ("passed", 8))
        self.assertEqual(row["pruned_backups"], row["space_pruned"] + row["reserve_pruned"])
        self.assertGreater(row["total_bytes"], 0)
