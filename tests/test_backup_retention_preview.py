import unittest
from dataclasses import replace
from datetime import datetime

from scripts.backup_retention_preview import HKT, MIB, Point, forecast


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.now = int(datetime(2027, 1, 4, 0, 0, tzinfo=HKT).timestamp())
        self.rows = [Point(self.now-23+i, MIB, 1, "unproven") for i in range(24)]
        self.params = dict(successes=range(15, 25), as_of=self.now, total=100*MIB,
                           free=10*MIB, live_bytes=5*MIB, copy_budget=MIB)

    def run_preview(self, **kwargs):
        return forecast(self.rows, **(self.params | kwargs))

    def test_utc_sunday_hk_monday_and_missing_weeks(self):
        result = self.run_preview()
        self.assertEqual(result["weekly_points"], 2)
        self.assertEqual(result["protected"], 11)
        self.assertEqual(result["shortfall"], MIB)
        self.assertEqual(result["options"][-1]["count"], 0)
        self.assertEqual(result["options"][-1]["writes"], 0)
        self.assertEqual(result["options"][-2]["count"], 13)

    def test_rolling_weeks_keep_latest_and_deduplicate(self):
        self.rows = [replace(p, completed=self.now-(23-i)*86400) for i, p in enumerate(self.rows)]
        result = self.run_preview()
        self.assertEqual(result["weekly_points"], 4)
        # Week-ending offsets 0, 1, 8, 15. Only the last is outside the latest ten.
        self.assertEqual(result["protected"], 12)

    def test_singleton_and_migration_and_latest_failed_attempts(self):
        self.rows[4] = replace(self.rows[4], layout=2)
        self.rows[8] = replace(self.rows[8], disposition="hold")
        self.assertEqual(self.run_preview()["protected"], 15)
        self.assertEqual(self.run_preview(successes=range(11, 21))["protected"], 19)

    def test_budget_and_before_each_write(self):
        self.rows = [replace(p, disposition="redundant") for p in self.rows]
        result = self.run_preview(free=11*MIB)
        options = [o for o in result["options"] if o["scope"] == "reviewed"]
        self.assertEqual([o["count"] for o in options], [0, 3, 6, 13])
        self.assertEqual(options[0]["writes"], 1)
        self.assertTrue(options[2]["reserve_after_two"])
        self.assertFalse(options[1]["reserve_after_two"])
        result = self.run_preview(live_bytes=10*MIB, copy_budget=2*MIB)
        self.assertEqual(result["two_write_goal"], 23*MIB)
        self.assertEqual(result["options"][-1]["writes"], 2)

    def test_each_projected_write_must_fit_even_if_writer_threshold_is_lower(self):
        for free, expected in [(3, 0), (12, 1), (15, 1), (24, 2)]:
            result = self.run_preview(live_bytes=MIB, copy_budget=12*MIB, free=free*MIB)
            self.assertEqual(result["required"], 3*MIB)
            self.assertEqual(result["shortfall"], 0)
            self.assertEqual(result["options"][0]["writes"], expected)
        self.rows[0] = replace(self.rows[0], allocated=12*MIB)
        result = self.run_preview(live_bytes=MIB, free=15*MIB)
        self.assertEqual(result["options"][0]["writes"], 1)

    def test_holds_cannot_be_used_and_size_never_shrinks(self):
        self.rows[3] = replace(self.rows[3], allocated=2*MIB, disposition="hold")
        result = self.run_preview()
        self.assertEqual(result["copy_budget"], 2*MIB)
        self.assertEqual(result["options"][-2]["recovered"], 12*MIB)
        self.assertEqual(result["options"][-1]["recovered"], 0)

    def test_ambiguous_input(self):
        for invalid in (dict(successes=[2]*10), dict(successes=range(2, 8)),
                        dict(successes=range(16, 26)), dict(successes=[True, *range(2, 11)]),
                        dict(free=-1), dict(free=90*MIB), dict(as_of=self.now-1)):
            with self.assertRaises(ValueError):
                self.run_preview(**invalid)
        for invalid in (dict(layout=0), dict(completed=self.rows[1].completed),
                        dict(disposition=""), dict(allocated=False)):
            original = self.rows[0]
            self.rows[0] = replace(original, **invalid)
            with self.assertRaises(ValueError):
                self.run_preview()
            self.rows[0] = original

    def test_default_hold_and_mixed_evidence(self):
        self.rows[1] = Point(self.rows[1].completed, MIB, 1)
        self.rows[2] = replace(self.rows[2], disposition="redundant")
        options = self.run_preview()["options"]
        self.assertEqual(options[-1]["count"], 1)
        self.assertEqual(options[-1]["projected_free"], 11*MIB)
        self.assertTrue(all(row["retained"] >= 12 for row in options))

    def test_old_weeks_do_not_fill_a_gap_and_tiny_reserve_rounds_up(self):
        self.rows[0] = replace(self.rows[0], completed=self.now-28*86400)
        result = self.run_preview(total=100*MIB+1)
        self.assertEqual(result["weekly_points"], 2)
        self.assertEqual(result["two_write_goal"], 17*MIB+1)
        self.assertFalse(any(option["reserve_after_two"] for option in result["options"]
                             if option["scope"] == "reviewed"))
