import json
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
            self.ready.append(path.rename(self.directory / (f"20261210T00000{i}Z-" + path.name.split("-")[1])))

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
                with patch("scripts.backup_headroom.shutil.disk_usage", return_value=usage):
                    result = preview(self.directory)
                self.assertEqual(result["proposed_count"], min(3, count - 4))
                self.assertTrue(result["estimated_below_trigger"])
                self.assertGreaterEqual(result["remaining_markers"], 4)
                self.assertTrue(partial.is_dir())
                self.assertEqual(self.snapshot(), before)

    def test_strict_trigger_and_target(self):
        self.seed(7)
        size = verified_backup_bytes(self.ready[0])
        for free, expected in [(size, 0), (size - 1, 1)]:
            with patch("scripts.backup_headroom.shutil.disk_usage",
                       return_value=SimpleNamespace(total=10*size, free=free)):
                self.assertEqual(preview(self.directory)["proposed_count"], expected)

    def test_corruption_in_candidate_or_protected_snapshot_stops_preview(self):
        self.seed(7)
        for path in (self.ready[1], self.ready[-1]):
            file = path / "stores/fixture.json"
            file.write_text("{}")
            before = self.snapshot()
            with patch("scripts.backup_headroom.shutil.disk_usage",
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
