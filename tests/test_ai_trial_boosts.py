"""All inputs are synthetic. No member data, account, API or network."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from ai_trial import Funding, HK, Refused, Trial, UNIT, exposure, warnings
from ai_trial_policy import GuildBoosts
from ai_trial_preview import stamp

START = datetime(2027, 1, 10, 12, tzinfo=HK)
ZERO = GuildBoosts(0, True)
FUNDS = Funding(50_000_000, 40_000_000, True, True, True, True)
A, B = "sim-A", "sim-B"


class BoostFixtures(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.t = self.begin("default")

    def begin(self, name, *, opening=ZERO, funding=FUNDS, roster=None):
        t = Trial(self.root / (name + ".db"), enabled=True)
        t.open(START.date(), 30, funding, {A: (10, 0), B: (20, 0)} if roster is None else roster,
               opening=opening)
        return t

    def save(self, offset, count):
        return self.t.checkin(A, START + timedelta(days=offset), region_confirmed=True,
                              observation=GuildBoosts(count, True))

    def test_capacity_has_no_allocation_or_level_inputs(self):
        for count, limit in [(0, 8), (1, 9), (7, 15), (10, 18), (14, 22),
                             (19, 27), (20, 28), (21, 28)]:
            self.assertEqual(GuildBoosts(count, True).capacity, limit)
        for bad in [None, False, True, -1, 2.5, "10"]:
            observation = GuildBoosts(bad, True)
            self.assertFalse(observation.known)
            self.assertEqual(observation.capacity, 8)
        self.assertEqual(GuildBoosts(10, False).capacity, 8)
        self.assertEqual([GuildBoosts(n, True).capacity for n in [0, 1, 2, 0]], [8, 9, 10, 8])
        for i in range(4):
            self.save(i, 10)
        text = stamp(self.t, A, START + timedelta(days=4),
                     region_confirmed=True, observation=GuildBoosts(10, True))
        self.assertIn("5/18", text)
        # Identical server totals must not change when slots are reassigned.
        for _ in ("level", "other perk", "unused"):
            self.assertFalse(self.save(4, 10))
        s = self.t.snapshot()
        self.assertEqual(exposure(s)["daily"], 5 * UNIT)
        self.assertEqual(s["members"][A]["grants"]["extra"], 0)

    def test_drop_stale_and_unavailable_preserve_prepaid_points_and_holds(self):
        for i in range(10):
            self.assertEqual(self.save(i, 2), "saved")
        when = START + timedelta(days=10)
        before = self.t.reserve(A, 1, when, choice="astra", region_confirmed=True)
        self.assertEqual(before.remaining, 2)
        self.t = Trial(self.t.path, enabled=True)
        text = stamp(self.t, A, when, region_confirmed=True, observation=ZERO)
        self.assertIn("8 點待結算", text)
        self.assertIn("舊點保留", text)
        self.assertEqual(exposure(self.t.snapshot())["daily"], 10 * UNIT)
        self.t.settle(START.date(), 1, "astra", 0, 0, confirmed_free=True)
        for i, observed in enumerate([None, GuildBoosts(20, False), GuildBoosts(-1, True)], 11):
            self.assertEqual(self.t.checkin(A, START + timedelta(days=i),
                                           region_confirmed=True, observation=observed), "full")
        day = START + timedelta(days=14)
        # Ten retained, no trimming. At exactly eight there is still no room.
        self.assertEqual(self.t.reserve(A, 2, day, choice="sol", region_confirmed=True).remaining, 8)
        self.t.settle(START.date(), 2, "sol", 2000, 1000)
        self.assertEqual(self.save(14, 0), "full")
        self.assertEqual(self.t.reserve(A, 3, day, choice="terra", region_confirmed=True).remaining, 7)
        self.t.settle(START.date(), 3, "terra", 2000, 1000)
        self.assertFalse(self.save(14, 21))
        self.assertEqual(self.save(15, 0), "saved")
        with self.assertRaises(Refused):
            self.t.reserve(A, 4, START + timedelta(days=30), region_confirmed=True)

    def test_same_person_race_and_no_top_up_after_upgrade(self):
        for i in range(8):
            self.save(i, 0)
        self.assertEqual(self.save(8, 0), "full")
        self.assertFalse(self.save(8, 10))
        gate = Barrier(2)

        def claim(count):
            trial = Trial(self.t.path, enabled=True)
            gate.wait(timeout=3)
            return trial.checkin(A, START + timedelta(days=9), region_confirmed=True,
                                 observation=GuildBoosts(count, True))

        with ThreadPoolExecutor(2) as executor:
            self.assertCountEqual(executor.map(claim, [1, 20]), ["saved", False])
        self.assertEqual(exposure(self.t.snapshot())["daily"], 9 * UNIT)

    def test_first_verified_weight_uses_reserved_pool_not_fake_members(self):
        s = self.t.snapshot()
        self.assertEqual((s["k"], s["reference"], s["total"]), (0, 20, 40_000_000))
        self.assertEqual(s["pools"], dict(base=0, extra=24_000_000, bonus=2_000_000,
                                          daily=12_000_000, rank=2_000_000))
        self.assertFalse(warnings(s))
        self.assertEqual(sum(exposure(s).values()), 0)
        self.assertEqual(self.save(0, 1), "saved")
        mid = START + timedelta(days=15)
        with self.assertRaises(Refused):
            self.t.change(A, mid, 10, None)
        self.assertEqual(self.t.change(A, mid, 10, 1), "allocated")
        self.assertEqual(self.t.snapshot()["members"][A]["grants"]["extra"], 80)
        self.assertEqual(exposure(self.t.snapshot())["extra"], 600_000)
        ticket = self.t.reserve(A, 1, mid, choice="astra", region_confirmed=True)
        self.assertEqual(ticket.remaining, 72)
        self.t.settle(ticket.cycle, 1, ticket.model, 2000, 1000)
        for weight in [1, 0, 1]:
            self.assertEqual(self.t.change(A, mid, 10, weight), "unchanged")
        self.assertEqual(self.t.reserve(A, 2, mid, choice="astra", region_confirmed=True).remaining, 64)
        self.assertEqual(exposure(self.t.snapshot())["daily"], UNIT)

    def test_missing_is_not_zero_or_personal_evidence(self):
        for i, missing in enumerate([None, GuildBoosts(0), GuildBoosts(False, True), GuildBoosts(2, True)]):
            t = self.begin(str(i), opening=missing)
            self.assertEqual(t.change(A, START, 10, 1), "next cycle")
            self.assertEqual(exposure(t.snapshot())["extra"], 0)
        with self.assertRaises(Refused):
            self.begin("conflict", roster={A: (40, 1)})
        zero = self.begin("empty", roster={})
        self.assertFalse(zero.snapshot()["members"])
        self.assertEqual(zero.change(A, START, 40, 1), "allocated")

    def test_reserve_ceiling_80_percent_unknown_funds_and_rounding(self):
        for field in ("prices_known", "full_term", "approved", "exclusive"):
            with self.assertRaises(Refused):
                self.begin(field, funding=replace(FUNDS, **{field: False}))
        self.assertEqual(self.begin("higher", funding=replace(
            FUNDS, net=100_000_000, cap=50_000_000)).snapshot()["total"], 40_000_000)
        self.assertEqual(self.t.change(A, START, 10, 16), "allocated")
        self.assertEqual(warnings(self.t.snapshot()), {"extra"})
        self.assertEqual(self.t.change(B, START, 10, 5), "next cycle")
        self.assertEqual(self.t.change(B, START, 10, 4), "allocated")
        self.assertEqual(exposure(self.t.snapshot())["extra"], 24_000_000)
        self.assertEqual(self.t.change(B, START, 10, 5), "next cycle")
        self.assertEqual(self.t.snapshot()["members"][B]["grants"]["extra"], 640)
        low = self.begin("low", funding=replace(FUNDS, cap=1_999_999))
        self.assertEqual(low.change(A, START, 1, 1), "next cycle")
        self.assertEqual(self.begin("late").change(A, START + timedelta(days=29), 10, 1), "next cycle")

    def test_100_signins_unlock_only_today_and_preserve_club_credit(self):
        names = [f"sim-{chr(65 + i // 26)}{chr(65 + i % 26)}" for i in range(100)]
        t = self.begin("load", roster={name: (0, 0) for name in names})
        reports = [stamp(t, name, START, region_confirmed=True,
                         observation=GuildBoosts(20, True)) for name in names]
        self.assertTrue(all("＋10 Club Coin" in text for text in reports))
        self.assertEqual(sum("＋1 AI 點" in text for text in reports), 53)
        self.assertEqual(sum("簽到池額度不足" in text for text in reports), 47)
        self.assertEqual(exposure(t.snapshot())["daily"], 397_500)
        self.assertEqual(t.snapshot()["total"], 40_000_000)
