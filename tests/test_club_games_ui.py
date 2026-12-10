from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import config
from core.card_navigation import MAIN_MENU_ID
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
        back.channel = MagicMock(spec=discord.TextChannel)
        back.channel.permissions_for.return_value = back.permissions
        home = next(b for b in result["view"].children if b.custom_id == MAIN_MENU_ID)
        await home.callback(back)
        self.menu.open_main_menu.assert_awaited_once_with(back)

    async def test_duel_menu_invitation_then_acceptance_settles_actual_wallet(self):
        from features.menu_views import SectionMenuView

        opponent = MagicMock(spec=discord.Member)
        opponent.id, opponent.guild, opponent.roles = 8, self.guild, self.member.roles
        opponent.bot = opponent.pending = False
        opponent.display_name = "Opponent"
        self.member.display_name = "Challenger"
        users = {7: self.member, 8: opponent}
        channel = MagicMock(spec=discord.TextChannel)
        channel.id, channel.guild = 77, self.guild
        channel.permissions_for.return_value = discord.Permissions(view_channel=True, use_application_commands=True)
        self.guild.fetch_channel = AsyncMock(return_value=channel)
        self.guild.fetch_roles = AsyncMock(return_value=opponent.roles)
        self.guild.fetch_member = AsyncMock(side_effect=users.__getitem__)
        for player in users:
            self.store.claim(1, player, player, datetime.now(timezone.utc))

        def interaction(event_id, actor):
            result = self.interaction(event_id)
            result.user, result.channel_id, result.channel = users[actor], channel.id, channel
            return result

        async def enter(event_id, actor):
            inter = interaction(event_id, actor)
            menu = SectionMenuView(self.menu, "entertainment")
            button = next(b for b in menu.children if b.item.id == "dice_duel")
            await button.callback(inter)
            return inter.edit_original_response.call_args.kwargs["view"]

        entry = await enter(200, 7)
        select = next(child for child in entry.children if isinstance(child, discord.ui.UserSelect))
        select._values = [opponent]
        selection = interaction(201, 7)
        await select.callback(selection)
        stake = selection.response.send_modal.call_args.args[0]
        stake.amount._value = "3"
        await stake.on_submit(interaction(202, 7))
        self.assertEqual([self.store.balance(1, uid) for uid in users], [10, 10])

        recipient = await enter(203, 8)
        inbox = interaction(204, 8)
        await recipient.inbox.callback(inbox)
        picker = next(b for b in inbox.edit_original_response.call_args.kwargs["view"].children
                      if isinstance(b, discord.ui.Select))
        picker._values = [picker.options[0].value]
        detail = interaction(205, 8)
        await picker.callback(detail)
        reply = detail.edit_original_response.call_args.kwargs["view"]
        accepted = interaction(206, 8)
        with patch("features.club_duels.secrets.randbelow", side_effect=[5, 1]):
            await reply.accept.callback(accepted)
            await reply.accept.callback(interaction(207, 8))
        self.assertEqual([self.store.balance(1, uid) for uid in users], [13, 7])
        finished = accepted.edit_original_response.call_args.kwargs["view"]
        replay = interaction(208, 8)
        await finished.again.callback(replay)
        self.assertTrue(any(isinstance(b, discord.ui.UserSelect)
                            for b in replay.edit_original_response.call_args.kwargs["view"].children))
        self.assertEqual([self.store.balance(1, uid) for uid in users], [13, 7])
        channel.send.assert_not_called()

    async def test_private_dice_example_from_empty_wallet(self):
        view = (await self.open())["view"]
        self.assertTrue(view.enter.disabled)
        button = next(child for child in view.children if child.label == "骰面示範")
        self.assertFalse(button.disabled)
        with patch.object(self.store, "play_dice") as settle, patch("features.club_games_ui.publish_dice") as public:
            for attach in (True, False):
                click = self.interaction()
                click.app_permissions = discord.Permissions(attach_files=attach)
                await button.callback(click)
                click.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
                reply = click.edit_original_response.call_args.kwargs
                self.assertIn("3 + 4 + 5", reply["content"])
                self.assertIn("4 + 4 + 4", reply["content"])
                self.assertEqual([f.description for f in reply["attachments"]],
                                 ["骰子點數（從左至右）：4、4、4"] if attach else [])
                self.assertEqual(reply["allowed_mentions"].to_dict()["parse"], [])
                self.assertIn(MAIN_MENU_ID, [item.custom_id for item in reply["view"].children])
            for attribute, value in (("id", 8), ("roles", [])):
                with patch.object(self.member, attribute, value):
                    click = self.interaction()
                    await button.callback(click)
                    click.response.send_message.assert_awaited_once()
                    click.edit_original_response.assert_not_awaited()
            settle.assert_not_called()
            public.assert_not_called()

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
