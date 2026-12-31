import unittest
from dataclasses import FrozenInstanceError

from ai_trial_policy import COST, POOLS, Policy, increment


class PolicyTests(unittest.TestCase):
    def test_split_leaves_rounding_remainders_unassigned(self):
        self.assertEqual(COST, {"astra": 60_000, "sol": 15_000, "terra": 7_500})
        self.assertEqual(Policy().split(119), {"base": 71, "extra": 11, "bonus": 5, "daily": 23, "rank": 5})
        self.assertEqual(Policy().split(0), dict.fromkeys(POOLS, 0))
        large = 2**60 + 99
        self.assertEqual(Policy().split(large)["base"], large * 3 // 5)

    def test_invalid_settings(self):
        for shares in ((100,), (60, 10, 5, 20, 4), (-1, 91, 5, 0, 5),
                       (True, 89, 5, 0, 5), [60, 10, 5, 20, 5]):
            with self.subTest(shares=shares), self.assertRaises(ValueError):
                Policy(shares=shares)
        for args in ({"top_limit": -1}, {"second_limit": True}, {"bonus_max": 1.5}, {"days_per_bonus": 0}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                Policy(**args)
        with self.assertRaises(FrozenInstanceError):
            Policy().top_limit = 9

    def test_empty_or_insufficient_budget_issues_nothing(self):
        policy = Policy()
        self.assertEqual(policy.grants(1_000_000, {}, {"past": 12}), (0, {}))
        self.assertEqual(policy.grants(199_999, {"a": 2}, {}), (0, {}))
        self.assertEqual(policy.grants(200_000, {"a": 2}, {}), (1, {"a": (2, 0)}))
        no_base = Policy(shares=(0, 0, 100, 0, 0))
        self.assertEqual(no_base.grants(600_000, {"a": 1}, {"a": 30}), (0, {}))

    def test_weighted_base_and_equal_bonus_ceiling(self):
        weights = {"a": 2, "b": 1, "c": 1}
        days = {"a": 30, "b": 5, "past": 30}
        # Each member can use at most two of eight affordable bonus questions.
        self.assertEqual(Policy().grants(9_600_000, weights, days),
                         (24, {"a": (48, 2), "b": (24, 1), "c": (24, 0)}))

    def test_bonus_max_and_custom_policy(self):
        self.assertEqual(Policy().grants(20_000_000, {"a": 1}, {"a": 31}), (200, {"a": (200, 10)}))
        custom = Policy(shares=(50, 0, 50, 0, 0), days_per_bonus=2, bonus_max=4, top_limit=7, second_limit=2)
        self.assertEqual(custom.grants(1_200_000, {"a": 1, "b": 1}, {"a": 6, "b": 10}),
                         (5, {"a": (5, 3), "b": (5, 4)}))
        self.assertEqual(custom.tier(350), ("terra", 2))
        self.assertEqual(custom.tier(400), ("sol", 7))

    def test_invalid_counts_rejected_even_when_budget_is_zero(self):
        policy = Policy()
        for bad in (None, True, False, -1, 1.0, "1"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    policy.split(bad)
                with self.assertRaises(ValueError):
                    policy.tier(bad)
                with self.assertRaises(ValueError):
                    policy.grants(0, {"a": bad}, {})
                with self.assertRaises(ValueError):
                    policy.grants(0, {"a": 1}, {"a": bad})
        for invalid in (None, {"": 1}, {"a": 0}, {"a": 1, "b": None}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                policy.grants(10_000_000, invalid, {})

    def test_tier_boundaries(self):
        for level, expected in ((0, ("terra", 1)), (349, ("terra", 1)), (350, ("terra", 3)),
                                (399, ("terra", 3)), (400, ("sol", 5)), (401, ("sol", 5))):
            with self.subTest(level=level):
                self.assertEqual(Policy().tier(level), expected)

    def test_increment_only_above_peak_and_rounded_once(self):
        self.assertEqual(increment(5, 1, 3, 9, 30), 3)
        self.assertEqual(increment(5, 0, 3, 30, 30), 15)
        self.assertEqual(increment(5, 3, 4, 0, 30), 0)
        for current in (0, 2, 3):
            self.assertEqual(increment(5, 3, current, 20, 30), 0)

    def test_increment_rejects_invalid_period_or_count(self):
        for args in ((True, 1, 2, 1, 2), (1, -1, 1, 1, 2), (1, 0, 1.0, 1, 2),
                     (1, 0, 1, -1, 2), (1, 0, 1, 0, 0), (1, 0, 1, 3, 2)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                increment(*args)
