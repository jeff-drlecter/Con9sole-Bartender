"""Offline fixtures. No production inputs, credentials or Discord integration."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from ai_trial import Funding, HK, Refused, Trial, exposure
from ai_trial_policy import COST, Policy
from ai_trial_preview import PROMPT, SOURCE, ask, waiting_order

NOW = datetime(2027, 1, 10, 12, tzinfo=HK)
START = NOW.date()
LATER = NOW + timedelta(days=30)
BUDGET = Funding(100_000_000, 80_000_000, True, True, True, True)
A, B, C, D, E = ("sim-" + i for i in "ABCDE")
FIVE = {A: (400, 1), B: (350, 1), C: (300, 2), D: (0, 3), E: (0, 3)}


class LedgerTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "fixture.db"
        self.t = Trial(self.path, enabled=True)

    def open(self, roster, *, funds=BUDGET, days=30, policy=Policy()):
        self.t.open(START, days, funds, roster, policy)

    def use(self, member, number, when=NOW, inputs=2000, outputs=1000):
        receipt = self.t.reserve(member, number, when, region_confirmed=True)
        self.t.settle(receipt.cycle, number, receipt.model, inputs, outputs)
        return receipt

    def test_default_disabled_and_unknown_budget(self):
        with self.assertRaises(Refused):
            Trial(self.path).open(START, 30, BUDGET, FIVE)
        for field in ("exclusive", "approved", "prices_known", "full_term"):
            with self.assertRaises(Refused):
                self.open(FIVE, funds=replace(BUDGET, **{field: False}))
        for value in (0, -1, None, True, 1.5):
            self.assertEqual(replace(BUDGET, net=value).limit(), 0)
        self.assertFalse(self.path.exists())

    def test_unknown_boost_not_assumed_one(self):
        for value in (None, True, -1):
            with self.assertRaises(Refused):
                self.open({A: (400, value)})
        with self.assertRaises(Refused):
            self.open({"unreviewed": (400, 1)})
        self.open({A: (0, 0)})
        self.assertEqual(self.t.change(A, NOW, 0, 1), "next cycle")
        with self.assertRaisesRegex(Refused, "personal"):
            self.t.reserve(A, 1, NOW, region_confirmed=True)

    def test_weight_bonus_coins_and_no_rollover(self):
        self.open(FIVE)
        for i in range(9):
            when = NOW + timedelta(days=i)
            self.assertFalse(self.t.checkin(C, when, origin="gift"))
            self.assertFalse(self.t.checkin(C, when, coins=90))
            self.assertTrue(self.t.checkin(C, when))
            self.assertFalse(self.t.checkin(C, when))
            self.assertFalse(self.t.checkin(A, when, origin="wallet"))
        self.t.open(LATER.date(), 30, BUDGET, FIVE)
        state = self.t.snapshot()
        self.assertEqual(state["k"], 80)
        self.assertEqual([sum(state["members"][k]["grants"].values()) for k in FIVE],
                         [640, 640, 1304, 1920, 1920])
        self.assertEqual(self.use(C, 1, LATER).remaining, 162 * 8)
        self.assertEqual(exposure(self.t.snapshot())["base"], 48_000_000)
        self.t.open((LATER + timedelta(days=30)).date(), 30, BUDGET, {C: (20, 0)})
        with self.assertRaisesRegex(Refused, "check in"):
            self.t.reserve(C, 2, LATER + timedelta(days=30), region_confirmed=True)

    def test_extra_high_water_freeze_and_next_cycle(self):
        self.open(FIVE)
        later = NOW + timedelta(days=15)
        self.assertEqual(self.t.change(A, later, 400, 3), "allocated")
        self.assertEqual(self.use(A, 1, later).remaining, 159 * 8)
        self.t.change(A, later, 400, 2)
        self.assertEqual(self.use(A, 2, later).remaining, 158 * 8)
        self.t.change(A, later, 0, 0)
        with self.assertRaises(Refused):
            self.t.reserve(A, 3, later, region_confirmed=True)
        self.assertEqual(self.t.change(A, later, 0, 3), "unchanged")
        self.assertEqual(self.use(A, 4, later).remaining, 157 * 8)
        self.assertEqual(self.t.change(B, later, 350, 3), "next cycle")
        self.assertEqual(self.t.snapshot()["members"][B]["grants"]["extra"], 0)
        self.assertEqual(self.t.change("sim-F", later, 20, 1), "allocated")
        self.assertEqual(self.use("sim-F", 5, later).remaining, 39 * 8)
        self.assertEqual(exposure(self.t.snapshot())["extra"], 7_200_000)

    def test_one_person_can_use_all_their_questions_today(self):
        self.open({A: (400, 1), B: (350, 1)}, funds=replace(BUDGET, cap=1_200_000))
        self.t.checkin(A, NOW)
        for n in range(1, 7):
            ticket = self.use(A, n, inputs=1, outputs=0)
            self.assertEqual((ticket.model, ticket.remaining), ("astra", 8 * (6 - n)))
        self.assertTrue(ticket.personal_warning)
        with self.assertRaisesRegex(Refused, "personal"):
            self.t.reserve(A, 7, NOW + timedelta(days=1), region_confirmed=True)
        self.assertEqual(self.use(B, 8, NOW).remaining, 5 * 8)
        self.assertEqual(waiting_order(self.t, [A, B]), [B, A])

    def test_hong_kong_day_and_non_checkin_money(self):
        self.open({A: (100, 0)})
        utc = datetime(2027, 1, 10, 15, 59, tzinfo=timezone.utc)
        for source in ("transfer", "match", "gift", "adjustment"):
            self.assertFalse(self.t.checkin(A, utc, origin=source))
        with self.assertRaises(Refused):
            self.t.reserve(A, 1, utc, region_confirmed=True)
        self.assertTrue(self.t.checkin(A, utc))
        self.assertFalse(self.t.checkin(A, utc.astimezone(HK)))
        self.assertEqual(self.use(A, 2, utc).pool, "daily")
        tomorrow = utc + timedelta(minutes=1)
        with self.assertRaises(Refused):
            self.t.reserve(A, 3, tomorrow, region_confirmed=True)
        self.assertTrue(self.t.checkin(A, tomorrow))
        self.assertEqual(self.use(A, 4, tomorrow).pool, "daily")
        with self.assertRaises(Refused):
            self.t.checkin(A, utc)

    def test_priority_non_stacking_and_level_changes(self):
        self.open({A: (350, 0), B: (400, 0), C: (400, 1), D: (0, 1)})
        self.assertEqual(waiting_order(self.t, [B, D, C, A]), [D, C, B, A])
        for key in (A, B, C):
            self.t.checkin(key, NOW)
        self.assertEqual([self.use(A, n).pool for n in (1, 2, 3)], ["daily", "rank", "rank"])
        with self.assertRaisesRegex(Refused, "daily limit"):
            self.t.reserve(A, 4, NOW, region_confirmed=True)
        self.t.change(A, NOW, 400, 0)
        self.assertEqual(self.use(A, 4).remaining, 1)
        self.t.change(A, NOW, 399, 0)
        with self.assertRaises(Refused):
            self.t.reserve(A, 5, NOW, region_confirmed=True)
        self.assertEqual(self.use(B, 6).model, "sol")
        self.assertEqual(exposure(self.t.snapshot())["daily"], 22_500)
        self.assertEqual(self.use(C, 7).model, "astra")

    def test_exact_pool_and_one_micro_short(self):
        # Eligible ceiling = floor(cap * 5%) = 7,499 on the only day.
        self.open({A: (350, 0)}, funds=replace(BUDGET, cap=149_999), days=1)
        with self.assertRaisesRegex(Refused, "pool exhausted"):
            self.t.reserve(A, 1, NOW, region_confirmed=True)
        self.assertFalse(self.t.snapshot()["requests"])
        self.t.open(LATER.date(), 1, replace(BUDGET, cap=150_000), {A: (350, 0)})
        self.assertEqual(self.use(A, 1, LATER).pool, "rank")

    def test_one_micro_short_overall_and_daily_unlock(self):
        all_rank = Policy(shares=(0, 0, 0, 0, 100))
        self.open({A: (350, 0)}, funds=replace(BUDGET, cap=7499), days=1, policy=all_rank)
        with self.assertRaises(Refused):
            self.t.reserve(A, 1, NOW, region_confirmed=True)
        self.t.open(LATER.date(), 2, replace(BUDGET, cap=14_999), {A: (350, 0)}, all_rank)
        with self.assertRaises(Refused):
            self.t.reserve(A, 2, LATER, region_confirmed=True)
        self.assertEqual(self.use(A, 3, LATER + timedelta(days=1)).pool, "rank")

    def test_cost_ceiling_includes_unspent_commitments(self):
        self.open(FIVE)
        for i in range(30):
            for member in FIVE:
                self.t.checkin(member, NOW + timedelta(days=i))
        self.t.open(LATER.date(), 30, BUDGET, FIVE)
        self.assertEqual(exposure(self.t.snapshot())["bonus"], 3_000_000)
        before = sum(exposure(self.t.snapshot()).values())
        self.assertEqual(before, 51_000_000)
        self.t.reserve(C, 1, LATER, region_confirmed=True)
        self.assertEqual(sum(exposure(self.t.snapshot()).values()), before)
        self.t.settle(LATER.date(), 1, "astra", 2000, 1000)
        self.assertEqual(sum(exposure(self.t.snapshot()).values()), before)
        s = self.t.snapshot()
        maximum = before + sum(s["pools"][p] // cost * cost for p, cost in
                               [("extra", COST["astra"]), ("daily", COST["terra"]),
                                ("rank", COST["terra"])])
        self.assertEqual(maximum, 78_975_000)
        self.assertLessEqual(maximum, s["total"])

    def test_race_for_last_slot(self):
        self.open({A: (350, 0), B: (350, 0)}, funds=replace(BUDGET, cap=150_000), days=1)
        start = Barrier(2)

        def attempt(i):
            client = Trial(self.path, enabled=True)
            start.wait(timeout=3)
            try:
                client.reserve([A, B][i], i + 1, NOW, region_confirmed=True)
                client.settle(START, i + 1, "terra", 2000, 1000)
                return True
            except Refused:
                return False

        with ThreadPoolExecutor(2) as executor:
            self.assertCountEqual(executor.map(attempt, [0, 1]), [True, False])
        self.assertEqual(exposure(self.t.snapshot())["rank"], 7500)

    def test_unknown_charge_restart_and_duplicate(self):
        self.open({A: (350, 0), B: (399, 0), C: (400, 0)})
        self.t.reserve(A, 1, NOW, region_confirmed=True)
        self.t = Trial(self.path, enabled=True)
        for arguments in (("sol", 1, 1), ("terra", 2001, 1), ("terra", True, 1),
                          ("terra", None, None), ("terra", 1, 1001)):
            with self.assertRaises(Refused):
                self.t.settle(START, 1, *arguments)
        with self.assertRaisesRegex(Refused, "reconciliation"):
            self.t.reserve(B, 2, NOW, region_confirmed=True)
        self.t.change(A, NOW, 400, 0)
        with self.assertRaisesRegex(Refused, "reconciliation"):
            self.t.reserve(A, 3, NOW, region_confirmed=True)
        with self.assertRaises(Refused):
            self.t.open(LATER.date(), 30, BUDGET, FIVE)
        self.assertEqual(self.use(C, 4).model, "sol")
        self.t.settle(START, 1, "terra", 1, 0)
        self.assertEqual(exposure(self.t.snapshot())["rank"], 15_002)
        with self.assertRaises(Refused):
            self.t.settle(START, 1, "terra", 1, 0)
        with self.assertRaisesRegex(Refused, "duplicate"):
            self.t.reserve(B, 1, NOW, region_confirmed=True)

    def test_confirmed_refund_only_and_old_receipt(self):
        self.open(FIVE)
        self.t.reserve(A, 1, NOW, region_confirmed=True)
        with self.assertRaises(Refused):
            self.t.settle(START, 1, "astra", 0, 0)
        self.t.settle(START, 1, "astra", 0, 0, confirmed_free=True)
        with self.assertRaises(Refused):
            self.t.reserve(A, 1, NOW, region_confirmed=True)
        self.assertEqual(self.use(A, 2).remaining, 79 * 8)
        with self.assertRaises(Refused):
            self.t.open(START, 30, BUDGET, FIVE)
        self.t.open(LATER.date(), 30, BUDGET, FIVE)
        with self.assertRaisesRegex(Refused, "duplicate"):
            self.t.reserve(A, 1, LATER, region_confirmed=True)
        self.t.reserve(A, 3, LATER, region_confirmed=True)
        with self.assertRaises(Refused):
            self.t.settle(START, 3, "astra", 0, 0, confirmed_free=True)

    def test_question_preview_and_insufficient_evidence(self):
        self.open({A: (400, 0)})
        answer = asyncio.run(ask(self.t, A, 1, NOW, PROMPT, region_confirmed=True))
        for part in ("GPT-6.2 Sol", SOURCE, "2.5", "2026-12-25", "4 題"):
            self.assertIn(part, answer)
        unknown = asyncio.run(ask(self.t, A, 2, NOW, "下一次更新是哪天？", region_confirmed=True))
        self.assertIn("資料不足", unknown)
        self.assertNotIn(SOURCE, unknown)
        for text in ("", "https://example.org", "@here", "遊" * 300):
            with self.assertRaises(Refused):
                asyncio.run(ask(self.t, A, 3, NOW, text, region_confirmed=True))
        self.assertNotIn(PROMPT.encode(), self.path.read_bytes())
        self.assertEqual(len(self.t.snapshot()["requests"]), 2)

    def test_shared_commitments_are_not_personal_use(self):
        self.open(FIVE)
        answer = asyncio.run(ask(self.t, A, 1, NOW, PROMPT, region_confirmed=True))
        self.assertIn("共用預算", answer)
        self.assertIn("632 AI Coin", answer)
        self.assertNotIn("個人額度已用", answer)

    def test_cancel_after_reservation_never_auto_retries(self):
        self.open(FIVE)

        async def run():
            task = asyncio.create_task(ask(self.t, A, 1, NOW, PROMPT, region_confirmed=True))
            await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        asyncio.run(run())
        with self.assertRaisesRegex(Refused, "reconciliation"):
            Trial(self.path, enabled=True).reserve(B, 2, NOW, region_confirmed=True)
        self.assertEqual(self.t.snapshot()["requests"]["1"]["state"], "held")

    def test_640_coins_are_one_balance_not_an_extra_grant(self):
        self.open(FIVE)
        for i, model in enumerate(["astra"] * 60 + ["sol"] * 60 + ["terra"] * 40, 1):
            ticket = self.t.reserve(A, i, NOW, choice=model, region_confirmed=True)
            self.assertEqual(ticket.model, model)
            self.assertEqual(ticket.coins, {"astra": 8, "sol": 2, "terra": 1}[model])
            self.t.settle(START, i, model, 2000, 1000)
        self.assertEqual(ticket.remaining, 0)
        before = self.t.snapshot()
        self.assertEqual(sum(r["amount"] for r in before["requests"].values()), 4_800_000)
        self.assertEqual(exposure(before)["base"], 48_000_000)
        with self.assertRaisesRegex(Refused, "personal"):
            self.t.reserve(A, 161, NOW, choice="terra", region_confirmed=True)
        self.assertEqual(self.t.snapshot(), before)
        self.assertEqual(self.use(B, 162).remaining, 632)

    def test_last_coin_requires_explicit_selection(self):
        self.open({A: (400, 1)}, funds=replace(BUDGET, cap=100_000))
        for i in range(1, 8):
            ticket = self.t.reserve(A, i, NOW, choice="terra", region_confirmed=True)
            self.t.settle(START, i, "terra", 1, 1)
        self.assertEqual(ticket.remaining, 1)
        before = self.t.snapshot()
        for choice in ("astra", "sol", None, "image"):
            with self.assertRaises(Refused):
                self.t.reserve(A, 8, NOW, choice=choice, region_confirmed=True)
        self.assertEqual(before, self.t.snapshot())
        answer = asyncio.run(ask(self.t, A, 8, NOW, PROMPT, choice="terra", region_confirmed=True))
        self.assertIn("GPT-6.1 Terra", answer)
        self.assertIn("剩餘 0 AI Coin", answer)

    def test_unconfirmed_region_never_reserves(self):
        self.open({A: (400, 1), B: (400, 0)})
        before = self.t.snapshot()
        for key in (A, B):
            for value in (None, False, 1, "yes"):
                with self.assertRaisesRegex(Refused, "region"):
                    asyncio.run(ask(self.t, key, 1, NOW, PROMPT, region_confirmed=value))
            with self.assertRaisesRegex(Refused, "region"):
                self.t.reserve(key, 1, NOW)
        self.assertEqual(before, self.t.snapshot())

    def test_bonus_spans_two_pools_and_unknown_holds_all_choices(self):
        self.open({A: (400, 1)})
        for i in range(3):
            self.t.checkin(A, NOW + timedelta(days=i))
        small = Policy(shares=(50, 0, 50, 0, 0))
        self.t.open(LATER.date(), 30, replace(BUDGET, cap=120_000), {A: (400, 1)}, small)
        ticket = self.t.reserve(A, 1, LATER, choice="terra", region_confirmed=True)
        self.assertEqual(ticket.remaining, 15)
        self.t.settle(LATER.date(), 1, "terra", 2000, 1000)
        held = self.t.reserve(A, 2, LATER, choice="astra", region_confirmed=True)
        self.assertEqual(held.remaining, 7)
        self.assertEqual(self.t.snapshot()["requests"]["2"]["debits"], {"base": 7, "bonus": 1})
        with self.assertRaisesRegex(Refused, "reconciliation"):
            Trial(self.path, enabled=True).reserve(A, 3, LATER, choice="sol", region_confirmed=True)
        self.t.settle(LATER.date(), 2, "astra", 0, 0, confirmed_free=True)
        self.assertEqual(self.t.reserve(A, 4, LATER, choice="sol", region_confirmed=True).remaining, 13)

    def test_race_for_final_personal_coin(self):
        self.open({A: (0, 1)}, funds=replace(BUDGET, cap=100_000))
        for n in range(1, 8):
            self.t.reserve(A, n, NOW, choice="terra", region_confirmed=True)
            self.t.settle(START, n, "terra", 2000, 1000)
        barrier = Barrier(2)

        def attempt(n):
            client = Trial(self.path, enabled=True)
            barrier.wait(timeout=3)
            try:
                return client.reserve(A, n, NOW, choice="terra", region_confirmed=True).remaining
            except Refused:
                return None

        with ThreadPoolExecutor(2) as executor:
            self.assertCountEqual(executor.map(attempt, [8, 9]), [0, None])
        self.assertEqual(len(self.t.snapshot()["requests"]), 8)

    def test_timeout_after_dispatch_keeps_coin_reservation(self):
        self.open(FIVE)

        async def run():
            async def interrupted():
                self.t.reserve(A, 1, NOW, choice="terra", region_confirmed=True)
                await asyncio.Event().wait()

            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(interrupted(), timeout=0.05)

        asyncio.run(run())
        reopened = Trial(self.path, enabled=True)
        receipt = reopened.snapshot()["requests"]["1"]
        self.assertEqual((receipt["debits"], receipt["amount"], receipt["state"]),
                         ({"base": 1}, 7500, "held"))
        with self.assertRaisesRegex(Refused, "reconciliation"):
            reopened.reserve(A, 2, NOW, choice="sol", region_confirmed=True)
