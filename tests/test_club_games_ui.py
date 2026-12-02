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
                  response=NS(defer=AsyncMock(), send_message=AsyncMock()),
                  edit_original_response=AsyncMock(),
                  client=NS(get_cog={"Menu": self.menu, "DailyCheckin": self.cog}.get))

    async def open(self):
        interaction = self.interaction()
        menu = QuickBarView(self.menu)
        button = next(child for child in menu.children if child.custom_id == "bartender:quick:club_games")
        await button.callback(interaction)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        return interaction.edit_original_response.call_args.kwargs

    async def test_main_menu_private_game_settles_once_and_returns_home(self):
        self.store.claim(1, 7, 82, datetime.now(timezone.utc))
        panel = await self.open()
        self.assertIn("餘額：10", panel["content"])
        self.assertIn("猜大小", panel["content"])
        view = panel["view"]
        click = self.interaction(101)
        await view.big.callback(click)
        result = click.edit_original_response.call_args.kwargs
        self.assertIn("你買了「大」", result["content"])
        self.assertIn(f"結算後餘額：{self.store.balance(1, 7)}", result["content"])
        self.assertIn(self.store.balance(1, 7), (5, 15))
        retry = self.interaction(102)
        await view.small.callback(retry)
        self.assertEqual(retry.edit_original_response.call_args.kwargs["content"], result["content"])
        self.assertEqual(result["allowed_mentions"].to_dict()["parse"], [])
        back = self.interaction(103)
        await result["view"].home.callback(back)
        self.menu.open_main_menu.assert_awaited_once_with(back)

    async def test_no_funds_and_revoked_or_wrong_account(self):
        self.member.roles.append(NS(id=22, name="語境偏好｜香港", managed=False, permissions=discord.Permissions.none()))
        panel = await self.open()
        self.assertIn("買大細", panel["content"])
        self.assertIn("/簽到", panel["content"])
        view = panel["view"]
        self.assertTrue(view.big.disabled and view.small.disabled)
        self.store.claim(1, 7, 83, datetime.now(timezone.utc))
        view = (await self.open())["view"]
        for attribute, value in (("id", 8), ("roles", []), ("pending", True)):
            with self.subTest(attribute=attribute), patch.object(self.member, attribute, value):
                click = self.interaction(101)
                await view.big.callback(click)
                self.assertTrue(click.response.send_message.call_args.kwargs["ephemeral"])
                click.edit_original_response.assert_not_awaited()
        self.assertEqual(self.store.balance(1, 7), 10)
