import json
import unittest
from dataclasses import asdict

if __package__:
    from .ai_trial_tag import TagTrial
else:
    from ai_trial_tag import TagTrial


class TagTrialTests(unittest.TestCase):
    def setUp(self):
        self.trial = TagTrial()

    def observe(self, sequence, total, **overrides):
        flags = dict(enabled=True, private_authorized=True, fresh=True)
        return self.trial.preview(sequence, total, **(flags | overrides))

    def test_requires_explicit_private_permission_every_time(self):
        self.assertIsNone(self.trial.preview(0, 3, fresh=True, private_authorized=True))
        self.assertIsNone(self.trial.preview(0, 3, fresh=True, enabled=True))
        self.assertIsNone(self.observe(0, 3, enabled=1))
        self.assertEqual(self.trial, TagTrial())
        self.assertIn("手動預留", self.observe(0, 3))
        self.assertIsNone(self.observe(1, 0, private_authorized=False))
        self.assertIsNone(self.observe(1, 0, private_authorized="yes"))
        self.assertEqual(self.trial, TagTrial(0, 3))

    def test_first_eligible_and_recovery(self):
        for seq, count in enumerate((0, 1, 2)):
            self.assertIsNone(self.observe(seq, count))
        self.assertIn("手動預留", self.observe(3, 3))
        self.assertIsNone(self.observe(4, 3))
        self.assertIsNone(self.observe(5, 19))
        self.assertIn("不足", self.observe(6, 2))
        self.assertIsNone(self.observe(7, 0))
        self.assertIn("手動預留", self.observe(8, 12))

    def test_downward_boundaries(self):
        self.assertIn("手動預留", self.observe(0, 18))
        for seq, level in enumerate((17, 10, 5), start=1):
            self.assertIsNone(self.observe(2 * seq, level))
            self.assertIn("優先保留", self.observe(2 * seq + 1, level - 1))
        self.assertIn("無緩衝", self.observe(8, 3))
        self.assertIn("不足", self.observe(9, 2))

    def test_jumps_collapse_to_one_most_relevant_suggestion(self):
        for count, hint in ((4, "優先保留"), (3, "無緩衝"), (0, "不足")):
            with self.subTest(count=count):
                self.trial = TagTrial(0, 21)
                result = self.observe(1, count)
                self.assertIn(f"總數 {count}。", result)
                self.assertIn(hint, result)
                self.assertEqual(sum(word in result for word in ("優先保留", "無緩衝", "不足")), 1)

    def test_unknown_or_expired_never_becomes_zero(self):
        self.observe(0, 17)
        for invalid in (None, -1, True, False, 0.0, "0"):
            self.assertIsNone(self.observe(1, invalid))
        for invalid in (None, True, -1, 1.5, "1"):
            self.assertIsNone(self.observe(invalid, 0))
        self.assertIsNone(self.observe(1, 0, fresh=False))
        self.assertIsNone(self.trial.preview(1, 0, enabled=True, private_authorized=True))
        self.assertEqual(self.trial, TagTrial(0, 17))
        self.assertIn("優先保留", self.observe(2, 16))

    def test_restart_rejects_replay_and_out_of_order(self):
        self.observe(10, 17)
        self.observe(11, 9)
        snapshot = json.dumps(asdict(self.trial))
        self.trial = TagTrial(**json.loads(snapshot))
        self.assertIsNone(self.observe(10, 17))
        self.assertIsNone(self.observe(11, 9))
        self.assertIsNone(self.observe(11, 3))
        self.assertIsNone(self.observe(12, 8))
        self.assertIn("優先保留", self.observe(13, 4))
        with self.assertRaises(ValueError):
            TagTrial(13, None)

    def test_private_failure_has_no_fallback_or_retry(self):
        self.assertIsNone(self.observe(0, 4, private_ok=False))
        self.assertIsNone(self.observe(0, 4))
        self.assertIsNone(self.observe(1, 4))
        self.assertIn("無緩衝", self.observe(2, 3))
