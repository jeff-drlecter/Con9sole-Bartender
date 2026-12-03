from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import config
from cogs.daily_checkin import DailyCheckin
from features.daily_checkin import CheckinStore
from features.menu_views import QuickBarView


class ClubGameTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = CheckinStore(Path(directory.name) / "coins.sqlite3")
        self.cog = object.__new__(DailyCheckin)
        self.cog.store = self.store
        self.guild = NS(id=1)
        self.member = MagicMock(spec=discord.Member)
        self.member.guild = self.guild
        self.member.id = 7
        self.member.bot = self.member.pending = False
        self.member.roles = [NS(name="Verified", id=20, managed=False, permissions=discord.Permissions.none())]
        self.enterContext(patch.multiple(config, GUILD_ID=1, VERIFIED_ROLE_ID=20))
        self.menu = MagicMock()
        self.menu.open_main_menu = AsyncMock()

    def interaction(self, id=100):
        return NS(id=id, guild_id=1, user=self.member, guild=self.guild,
                  permissions=discord.Permissions(view_channel=True, use_application_commands=True),
                  response=NS(defer=AsyncMock(), send_message=AsyncMock(), send_modal=AsyncMock()),
                  followup=NS(send=AsyncMock()),
                  edit_original_response=AsyncMock(),
                  client=NS(get_cog={"Menu": self.menu, "DailyCheckin": self.cog}.get))

    async def open(self):
        interaction = self.interaction()
        from features.menu_views import SectionMenuView
        menu = SectionMenuView(self.menu, "entertainment")
        button = next(child for child in menu.children if child.custom_id == "bartender:entertainment:club_games")
        await button.callback(interaction)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        return interaction.edit_original_response.call_args.kwargs

    async def submit(self, panel, amount):
        click = self.interaction(105)
        await panel["view"].enter.callback(click)
        modal = click.response.send_modal.call_args.args[0]
        modal.amount._value = amount
        submitted = self.interaction(106)
        await modal.on_submit(submitted)
        return submitted

    async def test_main_menu_private_game_settles_once_and_returns_home(self):
        self.store.claim(1, 7, 82, datetime.now(timezone.utc))
        panel = await self.open()
        self.assertIn("餘額：10", panel["content"])
        self.assertIn("猜大小", panel["content"])
        self.assertFalse(any(b.label == "買大" for b in panel["view"].children))
        submitted = await self.submit(panel, "7")
        self.assertEqual(self.store.balance(1, 7), 10)
        view = submitted.edit_original_response.call_args.kwargs["view"]
        click = self.interaction(101)
        await view.big.callback(click)
        result = click.edit_original_response.call_args.kwargs
        self.assertIn("你買了「大」", result["content"])
        self.assertIn(f"結算後餘額：{self.store.balance(1, 7)}", result["content"])
        self.assertIn(self.store.balance(1, 7), (3, 17))
        retry = self.interaction(102)
        await view.small.callback(retry)
        self.assertEqual(retry.edit_original_response.call_args.kwargs["content"], result["content"])
        self.assertEqual(result["allowed_mentions"].to_dict()["parse"], [])
        result_balance = self.store.balance(1, 7)
        replay = self.interaction(110)
        await result["view"].again.callback(replay)
        fresh = replay.edit_original_response.call_args.kwargs["view"]
        self.assertEqual(fresh.round_id, replay.id)
        self.assertNotEqual(fresh.round_id, view.round_id)
        self.assertIn("填寫注碼", [button.label for button in fresh.children])
        self.assertEqual(self.store.balance(1, 7), result_balance)
        other = self.interaction(111)
        with patch.object(self.member, "id", 8):
            await result["view"].again.callback(other)
        other.response.send_message.assert_awaited_once()
        other.edit_original_response.assert_not_awaited()
        back = self.interaction(103)
        await result["view"].home.callback(back)
        self.menu.open_main_menu.assert_awaited_once_with(back)

    async def test_no_funds_and_revoked_or_wrong_account(self):
        self.member.roles.append(NS(id=22, name="語境偏好｜香港", managed=False, permissions=discord.Permissions.none()))
        panel = await self.open()
        self.assertIn("買大細", panel["content"])
        self.assertIn("/簽到", panel["content"])
        view = panel["view"]
        self.assertTrue(view.enter.disabled)
        self.store.claim(1, 7, 83, datetime.now(timezone.utc))
        view = (await self.submit(await self.open(), "4")).edit_original_response.call_args.kwargs["view"]
        for attribute, value in (("id", 8), ("roles", []), ("pending", True)):
            with self.subTest(attribute=attribute), patch.object(self.member, attribute, value):
                click = self.interaction(101)
                await view.big.callback(click)
                self.assertTrue(click.response.send_message.call_args.kwargs["ephemeral"])
                click.edit_original_response.assert_not_awaited()
        self.assertEqual(self.store.balance(1, 7), 10)

    async def test_invalid_stake_or_insufficient_funds_never_unlocks_a_bet(self):
        self.store.claim(1, 7, 82, datetime.now(timezone.utc))
        panel = await self.open()
        for amount in ("", "0", "-2", "1.5", "1e2"):
            submitted = await self.submit(panel, amount)
            self.assertTrue(submitted.response.send_message.call_args.kwargs["ephemeral"])
            submitted.edit_original_response.assert_not_awaited()
        submitted = await self.submit(panel, "11")
        self.assertTrue(submitted.followup.send.call_args.kwargs["ephemeral"])
        submitted.edit_original_response.assert_not_awaited()
        self.assertEqual(self.store.balance(1, 7), 10)

    async def test_triple_button_shows_payout_before_bet_and_uses_original_stake_on_retry(self):
        self.store.claim(1, 7, 82, datetime.now(timezone.utc))
        panel = await self.open()
        submission = await self.submit(panel, "3")
        preview = submission.edit_original_response.call_args.kwargs
        self.assertIn("圍骰淨贏 72 幣", preview["content"])
        view = preview["view"]
        self.assertEqual({b.label for b in view.children if b.row == 0}, {"買大", "買小", "圍骰"})
        with patch("features.daily_checkin.secrets.randbelow", return_value=3):
            click = self.interaction(107)
            await view.triple.callback(click)
        result = click.edit_original_response.call_args.kwargs["content"]
        self.assertIn("「圍骰」3 幣", result)
        self.assertIn("+72", result)
        self.assertEqual(self.store.balance(1, 7), 82)
        retry = self.interaction(108)
        await view.small.callback(retry)
        self.assertEqual(retry.edit_original_response.call_args.kwargs["content"], result)
