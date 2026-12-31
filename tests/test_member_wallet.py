"""Exercise the real private entry points with temporary Club and mock AI books."""
import asyncio
import os
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import config
from cogs.daily_checkin import DailyCheckin
from cogs.menu import Menu
from features.daily_checkin import CheckinStore
from features.member_wallet import Points, ReservationDeclined, Wallet, WalletButton, member_wallet
from ai_trial import BOOST_POOLS, Funding, HK, Refused, Trial, _balance
from ai_trial_policy import GuildBoosts
from quick_bar_fakes import interaction, member

NOW = datetime(2027, 1, 10, 12, tzinfo=HK)


class MockPoints:
    """A synthetic allow-list, never a lookup of Discord member data."""
    def __init__(self, path):
        self.trial = Trial(path, enabled=True)
        self.trial.open(NOW.date(), 30, Funding(50_000_000, 40_000_000, True, True, True, True),
                        {"sim-A": (10, 0)}, opening=GuildBoosts(0, True))
        self.observation = GuildBoosts(10, True)
        self.region_ok = True
        self.uncertain = False
        self.calls = 0

    def checkin(self, guild, user, when):
        if (guild, user) != (1, 10):
            raise ValueError
        return self.trial.checkin("sim-A", when, region_confirmed=self.region_ok,
                                  observation=self.observation)

    def read(self, guild, user, when):
        if (guild, user) != (1, 10):
            raise ValueError
        s = self.trial.snapshot()
        expiry = date.fromordinal(s["start"] + s["days"] - 1)
        account = s["members"]["sim-A"]
        booster = account["boosts"] > 0
        pools = BOOST_POOLS if booster else ("daily",)
        remaining = sum(_balance(s, "sim-A", pool) for pool in pools)
        held = sum(sum(r["debits"].values()) for r in s["requests"].values()
                   if r["member"] == "sim-A" and r["state"] == "held")
        return Points(remaining, held, None if booster else self.observation.capacity,
                      expiry, self.region_ok and (booster or account["level"] < 350))

    def confirm(self, guild, user, when, request, model, expected):
        if self.read(guild, user, when) != expected:
            raise ReservationDeclined
        try:
            ticket = self.trial.reserve(
                "sim-A", request, when, choice=model.lower(), region_confirmed=self.region_ok,
                observation=self.observation, expected_remaining=expected.available,
                expected_expiry=expected.expires,
                expected_source="booster" if expected.capacity is None else "saved")
        except Refused as exc:
            # Only a proven rejection before reservation is safe to report as no debit.
            # A duplicate could refer to an earlier, still outstanding request.
            if str(exc) == "duplicate request":
                raise
            raise ReservationDeclined from exc
        self.calls += 1
        if not self.uncertain:
            self.trial.settle(ticket.cycle, request, ticket.model, 2000, 1000)
        return self.read(guild, user, when)


def button(view, prefix):
    return next(item for item in view.children if (item.label or "").startswith(prefix))


class PrivateWalletTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.multiple(config, GUILD_ID=1, DAILY_CHECKIN_CHANNEL_ID=100))
        self.bot = MagicMock()
        self.daily = object.__new__(DailyCheckin)
        self.daily.store = CheckinStore(Path(tmp.name) / "club.db")
        self.daily.bot = self.bot
        self.points = MockPoints(Path(tmp.name) / "ai.db")
        self.daily.wallet = Wallet(self.daily.store, self.points)
        self.guild = NS(id=1, me=NS(id=50))
        self.user = member(guild=self.guild)
        self.user.pending = False
        self.user.roles = [NS(id=config.VERIFIED_ROLE_ID, name="verified", managed=False,
                              permissions=discord.Permissions.none())]
        self.user.display_name = "合成會員"
        self.guild.fetch_member = AsyncMock(return_value=self.user)
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.id = 100
        self.channel.guild = self.guild
        self.channel.permissions_for.return_value = discord.Permissions(
            view_channel=True, send_messages=True, use_application_commands=True)
        self.channel.send = AsyncMock(return_value=NS(id=50))
        self.bot.cogs = {"DailyCheckin": self.daily}
        self.bot.get_cog.side_effect = self.bot.cogs.get
        self.now = NOW

    def inter(self, identity=10, private=True):
        user = self.user if identity == 10 else member(identity, guild=self.guild)
        inter = interaction(user=user, guild=self.guild, channel=self.channel)
        inter.client = self.bot
        inter.created_at = self.now
        inter.message.flags = discord.MessageFlags(ephemeral=private)
        return inter

    async def checkin(self, ident=1):
        inter = self.inter()
        inter.id = ident
        await DailyCheckin.checkin.callback(self.daily, inter)
        inter.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        return inter.edit_original_response.await_args.kwargs

    async def tap(self, control, identity=10, private=True, *, request=900):
        inter = self.inter(identity, private)
        inter.id = request
        await control.callback(inter)
        inter.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        inter.followup.send.assert_not_called()
        self.assertEqual(inter.edit_original_response.await_count, 1)
        return inter.edit_original_response.await_args.kwargs

    async def wallet_panel(self):
        response = await self.checkin()
        return await self.tap(button(response["view"], "我的錢包"))

    async def test_real_checkin_private_only_and_duplicate(self):
        panel = await self.wallet_panel()
        for fragment in ("俱樂部幣", "10", "可用 1", "待結算 0", "18 格", "2027-02-08", "Astra 8"):
            self.assertIn(fragment, panel["embed"].description)
        self.assertIn("差 7 點", button(panel["view"], "Astra").label)
        duplicate = await self.checkin(2)
        self.assertIn("已簽到", duplicate["content"])
        self.channel.send.assert_awaited_once()
        sent = self.channel.send.await_args
        self.assertTrue(sent.kwargs["silent"])
        self.assertNotIn("AI", sent.args[0])
        self.assertEqual([b.label for b in sent.kwargs["view"].children], ["玩俱樂部遊戲"])
        self.assertEqual(self.daily.store.balance(1, 10), 10)
        self.assertEqual(self.points.read(1, 10, NOW).available, 1)

    async def test_real_menu_to_records_and_wallet(self):
        self.assertIn("可用 1", (await self.menu_wallet())["embed"].description)

    async def test_shipped_menu_has_no_model_or_claim_path(self):
        self.daily.wallet = member_wallet(self.daily.store)
        panel = await self.menu_wallet()
        self.assertIn("暫未開放", panel["embed"].description)
        self.assertNotIn("Terra", panel["embed"].description)
        self.assertIsNone(panel["view"])

    async def menu_wallet(self):
        await self.checkin()
        with patch("cogs.menu.init_stats_db"), patch("features.menu_actions.record_usage", new=AsyncMock()), \
                patch("features.menu_actions.add_member_hint", new=AsyncMock()):
            menu = Menu(self.bot)
            menu.record_usage = AsyncMock()
            menu._enforce_command_cooldown = AsyncMock(return_value=True)
            inter = self.inter()
            await Menu.menu.callback(menu, inter)
            home = inter.response.send_message.await_args.kwargs["view"]
            inter.response.is_done.return_value = False
            await next(b for b in home.children if b.item.id == "records").callback(inter)
            response = inter.response.send_message.await_args.kwargs
            self.assertTrue(response["ephemeral"])
            entry = button(response["view"], "我的錢包")
            self.assertIsInstance(entry, WalletButton)
            return await self.tap(entry)

    async def test_gate_disabled_preserves_flow_and_old_buttons_stop(self):
        first = await self.checkin()
        control = button(first["view"], "我的錢包")
        self.daily.wallet = None
        result = await self.tap(control)
        self.assertNotIn("embed", result)
        again = await self.checkin(2)
        self.assertFalse(any(isinstance(b, WalletButton) for b in again["view"].children))
        self.assertEqual(self.channel.send.await_count, 1)

    async def test_wrong_user_public_click_revoked_role_and_wrong_guild(self):
        response = await self.checkin()
        entry = button(response["view"], "我的錢包")
        with patch.object(self.daily.store, "balance") as balance:
            self.assertNotIn("embed", await self.tap(entry, identity=11))
            self.assertNotIn("embed", await self.tap(entry, private=False))
            with patch.object(config, "GUILD_ID", 2):
                self.assertNotIn("embed", await self.tap(entry))
            self.user.roles = []
            self.assertNotIn("embed", await self.tap(entry))
            balance.assert_not_called()

    async def test_off_distinct_from_failed_read_with_language_preference(self):
        self.user.roles.append(NS(id=33, name="語境偏好｜香港", managed=False,
                                  permissions=discord.Permissions.none()))
        self.daily.wallet = member_wallet(self.daily.store)
        panel = await self.wallet_panel()
        self.assertIn("唔互換", panel["embed"].description)
        self.assertIn("暫未開放", panel["embed"].description)
        self.assertIsNone(panel["view"])
        self.assertEqual(self.daily.store.balance(1, 10), 10)
        self.assertEqual(self.points.read(1, 10, NOW).available, 0)
        self.daily.wallet = Wallet(self.daily.store, self.points)
        with patch.object(self.points, "read", side_effect=OSError):
            failed = await self.wallet_panel()
            self.assertIn("暫未能核對", failed["embed"].description)
            self.assertIsNone(failed["view"])

    async def test_quote_insufficient_cancel_replay_and_simultaneous_confirmation(self):
        panel = await self.wallet_panel()
        self.assertIn("差 7 點", (await self.tap(button(panel["view"], "Astra")))["content"])
        terra = button(panel["view"], "Terra")
        quote = await self.tap(terra)
        self.assertIn("預留後餘 0", quote["content"])
        await self.tap(button(quote["view"], "取消"))
        await self.tap(button(quote["view"], "確認"))
        self.assertEqual(self.points.calls, 0)
        quote = await self.tap(terra)
        submit = button(quote["view"], "確認")
        await self.tap(submit, identity=11)
        self.assertEqual(self.points.calls, 0)
        await asyncio.gather(self.tap(submit), self.tap(submit))
        self.assertEqual(self.points.calls, 1)
        self.assertEqual(self.points.read(1, 10, NOW).available, 0)
        self.assertEqual(self.daily.store.balance(1, 10), 10)

    async def test_recheck_at_confirmation_and_unknown_hold(self):
        panel = await self.wallet_panel()
        quote = await self.tap(button(panel["view"], "Terra"))
        self.points.region_ok = False
        await self.tap(button(quote["view"], "確認"))
        self.assertEqual(self.points.calls, 0)
        self.points.region_ok = True
        self.points.uncertain = True
        quote = await self.tap(button(panel["view"], "Terra"))
        result = await self.tap(button(quote["view"], "確認"))
        self.assertIn("待確認", result["content"])
        frozen = await self.wallet_panel()
        self.assertIn("待結算 1", frozen["embed"].description)
        self.assertIsNone(frozen["view"])

    async def test_uncertain_receipt_does_not_retry_or_issue_twice(self):
        self.channel.send.side_effect = asyncio.TimeoutError
        with self.assertLogs("cogs.daily_checkin", level="ERROR"):
            response = await self.checkin()
        self.assertIn("未能確認", response["content"])
        await self.checkin(2)
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.points.read(1, 10, NOW).available, 1)

    async def test_member_card_preserved_for_success_and_duplicate(self):
        from features.drink_views import MemberCardView
        levels = NS(member_card=AsyncMock(side_effect=lambda inter: dict(
            view=MemberCardView(owner_id=inter.user.id), embed=discord.Embed(title="會員卡"))))
        self.bot.get_cog.side_effect = {"DailyCheckin": self.daily, "CommunityLevels": levels}.get
        for ident in (1, 2):
            result = await self.checkin(ident)
            self.assertEqual(result["embed"].title, "會員卡")
            labels = [item.label for item in result["view"].children]
            for label in ("我的錢包", "玩俱樂部遊戲"):
                self.assertEqual(labels.count(label), 1)
        self.channel.send.assert_awaited_once()

    async def test_expired_or_changed_balance_cannot_confirm(self):
        panel = await self.wallet_panel()
        quote = await self.tap(button(panel["view"], "Terra"))
        self.now += timedelta(days=1)
        await self.checkin(2)
        result = await self.tap(button(quote["view"], "確認"))
        self.assertIn("變更", result["content"])
        panel = await self.wallet_panel()
        quote = await self.tap(button(panel["view"], "Sol"))
        self.now += timedelta(days=30)
        result = await self.tap(button(quote["view"], "確認"))
        self.assertIn("未新增扣點", result["content"])
        self.assertEqual(self.points.calls, 0)

    async def test_failure_in_ai_credit_does_not_retry_public_receipt(self):
        with patch.object(self.points, "checkin", side_effect=OSError) as award:
            result = await self.checkin()
            self.assertIn("結果待確認", result["content"])
            await self.checkin(2)
            award.assert_called_once()
        self.assertEqual(self.daily.store.balance(1, 10), 10)
        self.channel.send.assert_awaited_once()

    async def test_lost_race_after_quote_does_not_double_debit(self):
        await self.checkin()
        self.now += timedelta(days=1)
        await self.checkin(2)
        offer = self.points.read(1, 10, self.now)
        self.points.confirm(1, 10, self.now, 91, "Terra", offer)
        with self.assertRaisesRegex(ValueError, "stale balance"):
            self.points.trial.reserve("sim-A", 92, self.now, choice="terra", region_confirmed=True,
                                      expected_remaining=offer.available, expected_expiry=offer.expires)
        self.assertEqual(self.points.read(1, 10, self.now).available, 1)

    async def test_independent_quotes_report_only_one_confirmed_debit(self):
        await self.checkin()
        self.now += timedelta(days=1)
        second = await self.checkin(2)
        panel = await self.tap(button(second["view"], "我的錢包"))
        self.assertIn("可用 2", panel["embed"].description)
        terra = button(panel["view"], "Terra")
        controls = [button((await self.tap(terra))["view"], "確認") for _ in range(2)]
        reserve = self.points.trial.reserve
        barrier = Barrier(2, timeout=2)

        def together(*args, **kwargs):
            barrier.wait()
            return reserve(*args, **kwargs)

        with patch.object(self.points.trial, "reserve", side_effect=together):
            results = await asyncio.gather(*(self.tap(c, request=i) for i, c in enumerate(controls, 71)))
        lines = [r["content"] for r in results]
        self.assertEqual(sum("模擬完成" in line for line in lines), 1)
        self.assertEqual(sum("本次未扣點" in line for line in lines), 1)
        self.assertEqual(self.points.calls, 1)
        self.assertEqual(self.points.read(1, 10, self.now).available, 1)

    async def test_booster_and_saved_balances_do_not_stack_or_follow_club_changes(self):
        await self.checkin()
        self.daily.store.adjust_coins(1, 20, 10, 30, 5, "fixture", self.now, 10)
        self.daily.store.play_dice(1, 10, 31, "big", 1)
        self.assertEqual(self.points.read(1, 10, self.now).available, 1)
        self.now += timedelta(days=15)
        self.points.trial.change("sim-A", self.now, 10, 1)
        second = await self.checkin(2)
        self.assertIn("簽到進度", second["content"])
        panel = await self.tap(button(second["view"], "我的錢包"))
        self.assertIn("可用 80", panel["embed"].description)
        self.assertNotIn("儲位", panel["embed"].description)
        quote = await self.tap(button(panel["view"], "Astra"))
        self.assertIn("預留後餘 72", quote["content"])
        result = await self.tap(button(quote["view"], "確認"))
        self.assertIn("剩餘 72", result["content"])
        self.points.trial.change("sim-A", self.now, 10, 0)
        self.assertEqual(self.points.read(1, 10, self.now).available, 1)
        with self.assertRaisesRegex(Refused, "stale source"):
            self.points.trial.reserve("sim-A", 93, self.now, choice="terra", region_confirmed=True,
                                      expected_remaining=1, expected_source="booster")

    async def test_unsettled_booster_hold_does_not_occupy_ordinary_slots(self):
        await self.checkin()
        self.now += timedelta(days=15)
        self.points.trial.change("sim-A", self.now, 10, 1)
        self.points.uncertain = True
        offer = self.points.read(1, 10, self.now)
        self.points.confirm(1, 10, self.now, 65, "Astra", offer)
        self.points.trial.change("sim-A", self.now, 10, 0)
        self.points.observation = GuildBoosts(0, True)
        self.now += timedelta(days=1)
        second = await self.checkin(2)
        panel = await self.tap(button(second["view"], "我的錢包"))
        description = panel["embed"].description
        for text in ("可用 2", "待結算 8", "儲位 8 格", "只有普通儲點預留的部分會佔儲位"):
            self.assertIn(text, description)
        self.assertIsNone(panel["view"])

    async def test_wallet_only_without_keys_preserves_existing_coins_and_pending_rows(self):
        root = self.daily.store.path.parent
        with patch("cogs.daily_checkin.DATA_DIR", root), patch.dict(os.environ, {}, clear=True):
            self.daily = DailyCheckin(self.bot)
            self.bot.cogs["DailyCheckin"] = self.daily
            self.assertIsNone(self.daily.wallet.points)
            first = await self.checkin()
            entry = button(first["view"], "我的錢包")
            panel = await self.tap(entry)
            self.assertIn("結餘 0　可用 0　待結算 0", panel["embed"].description)
            self.assertIn("暫未開放", first["content"])
            self.assertIsNone(panel["view"])
            with sqlite3.connect(self.daily.store.path) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM wallet_ai_balances").fetchone()[0], 0)
                db.executemany("INSERT INTO wallet_ai_balances VALUES(?,?,?,?,?)",
                               [(1, 10, 5, 2, "2027-01-10"), (1, 11, 92, 3, "2027-02-10")])
            db.close()
            with patch.dict(os.environ, {"MEMBER_WALLET_ENABLED": "0"}):
                self.daily = DailyCheckin(self.bot)
                self.bot.cogs["DailyCheckin"] = self.daily
                self.assertIsNone(self.daily.wallet)
                self.assertNotIn("embed", await self.tap(entry))
                self.assertEqual(self.daily.store.balance(1, 10), 10)
            self.daily = DailyCheckin(self.bot)
            self.bot.cogs["DailyCheckin"] = self.daily
            duplicate = await self.checkin(2)
            entry = button(duplicate["view"], "我的錢包")
            before = (await self.tap(entry))["embed"].description
            self.assertIn("結餘 5　可用 0　待結算 2", before)
            self.assertNotIn("92", before)
            self.now += timedelta(days=1)
            after = (await self.tap(entry))["embed"].description
            self.assertIn("結餘 0　可用 0　待結算 2", after)
            self.assertEqual(self.daily.store.balance(1, 10), 10)
            self.channel.send.assert_awaited_once()

    async def test_optional_schema_failure_does_not_block_club(self):
        with patch("features.member_wallet.connect_sqlite", side_effect=sqlite3.OperationalError):
            self.daily.wallet = member_wallet(self.daily.store)
        self.assertIsNone(self.daily.wallet)
        result = await self.checkin()
        self.assertEqual(self.daily.store.balance(1, 10), 10)
        self.assertNotIn("AI", result["content"])
