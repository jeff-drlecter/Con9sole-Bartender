import unittest
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from features.resource_health import ResourceTrend


class ResourceTests(unittest.TestCase):
    def test_vm_headroom_alerts_and_bounded_sample_window(self):
        trend = ResourceTrend()
        counters = iter(range(6))

        def open_metric(path):
            if path.name == "stat":
                n = next(counters)
                return StringIO(f"cpu {n * 90} 0 0 {n * 10} 0 0 0 0 500 0")
            return StringIO("MemTotal: 200 kB\nMemAvailable: 40 kB\n")

        with patch("pathlib.Path.open", open_metric), \
                patch("features.resource_health.disk_usage", return_value=SimpleNamespace(total=100, free=5)):
            first = trend.sample("fixture")
            self.assertIn("未知", first.splitlines()[0])
            for _ in range(5):
                latest = trend.sample("fixture")
        cpu, ram, disk = latest.splitlines()
        self.assertEqual(cpu.count("10.0%"), 4)
        self.assertIn("⚠", cpu)
        self.assertEqual(ram.count("20.0%"), 4)
        self.assertNotIn("⚠", ram)
        self.assertIn("5.0%", disk)
        self.assertIn("⚠", disk)

    def test_unavailable_inputs_do_not_expose_paths_or_report_stale_values(self):
        trend = ResourceTrend()
        with patch("pathlib.Path.open", side_effect=[StringIO("invalid"), StringIO("")]), \
                patch("features.resource_health.disk_usage", side_effect=OSError("private/path")):
            report = trend.sample("private/path")
        self.assertEqual(report.count("未知"), 3)
        self.assertNotIn("private", report)
        self.assertNotIn("⚠", report)

    def test_current_free_and_total_are_mib_without_reusing_old_amounts_on_failure(self):
        trend = ResourceTrend()
        disk = SimpleNamespace(total=997076 * 1024, free=140848 * 1024)
        memory = "MemTotal: 524288 kB\nMemAvailable: 204800 kB\n"
        with patch("features.resource_health._cpu_ticks", return_value=None), \
                patch("pathlib.Path.open", side_effect=[StringIO(memory), OSError("error")]), \
                patch("features.resource_health.disk_usage", side_effect=[disk, OSError("error")]):
            sample = trend.sample("fixture")
            self.assertIn("200.0 / 512.0 MiB", sample)
            self.assertIn("14.1%（137.5 / 973.7 MiB）", sample)
            latest = trend.sample("fixture")
            self.assertNotIn("MiB", latest)
            self.assertIn("14.1% → 未知", latest)
