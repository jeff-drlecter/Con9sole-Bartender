from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from PIL import Image

import config
from cogs.daily_checkin import DailyCheckin
from features.club_blackjack import BlackjackStore
from features.menu_views import SectionMenuView


class BlackjackMenuTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch("cogs.daily_checkin.DATA_DIR", Path(directory)))
        self.enterContext(patch.multiple(config, GUILD_ID=1, VERIFIED_ROLE_ID=42))
        self.cog = DailyCheckin(MagicMock())
        self.member = MagicMock(spec=discord.Member)
        self.member.id = 7
        self.member.guild = NS(id=1)
        self.member.bot = self.member.pending = False
        self.member.roles = [NS(id=42, name="Verified", managed=False, permissions=discord.Permissions.none())]
        self.cog.store.claim(1, 7, 11, datetime.now(timezone.utc))

    def interaction(self, id):
        return NS(id=id, guild_id=1, user=self.member, guild=self.member.guild,
                  permissions=discord.Permissions(view_channel=True, use_application_commands=True),
                  response=NS(defer=AsyncMock(), send_message=AsyncMock(), send_modal=AsyncMock()),
                  edit_original_response=AsyncMock(), followup=NS(send=AsyncMock()),
                  client=NS(get_cog={"DailyCheckin": self.cog}.get))

    async def open(self, id):
        inter = self.interaction(id)
        view = SectionMenuView(MagicMock(), "entertainment")
        button = next(b for b in view.children if b.item.id == "blackjack")
        await button.callback(inter)
        inter.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        return inter.edit_original_response.call_args.kwargs

    async def test_illustration_changes_only_with_visible_cards_and_rules_are_private(self):
        from features.club_blackjack_ui import show_hand

        store = BlackjackStore(self.cog.store.path)
        with patch("features.club_blackjack._new_deck", return_value=["A♠","10♥","6♦","7♦","3♥"]):
            hand = store.begin(1, 7, 40, 3)
        inter = self.interaction(41)
        inter.app_permissions = discord.Permissions(attach_files=True)
        await show_hand(inter, store, hand)
        payload = inter.edit_original_response.call_args.kwargs
        picture, = payload["attachments"]
        self.assertEqual(picture.filename, "con9sole-21.png")
        self.assertNotIn("7♦", picture.description)
        with Image.open(BytesIO(picture.fp.getvalue())) as image:
            self.assertEqual((image.format, image.size, image.info), ("PNG", (880, 400), {}))
            image.verify()
        view = payload["view"]
        help_click = self.interaction(42)
        await view.rules.callback(help_click)
        reply = help_click.response.send_message.call_args
        self.assertTrue(reply.kwargs["ephemeral"])
        self.assertEqual(reply.kwargs["allowed_mentions"].to_dict()["parse"], [])
        self.assertIn("1 倍", reply.args[0])
        self.assertNotIn("7♦", reply.args[0])
        self.assertEqual(store.active(1, 7), hand)
        other = self.interaction(43)
        other.user = NS(id=111)
        await view.rules.callback(other)
        self.assertNotIn("1 倍", other.response.send_message.call_args.args[0])
        revoked = self.interaction(44)
        revoked.permissions.view_channel = False
        await view.rules.callback(revoked)
        self.assertNotIn("1 倍", revoked.response.send_message.call_args.args[0])
        stand = self.interaction(45)
        stand.app_permissions = inter.app_permissions
        await view.stand.callback(stand)
        final = stand.edit_original_response.call_args.kwargs
        self.assertIn("7♦", final["content"])
        self.assertNotEqual(picture.fp.getvalue(), final["attachments"][0].fp.getvalue())
        self.assertEqual(self.cog.store.balance(1, 7), 10)

    async def test_missing_permission_or_render_failure_removes_any_previous_picture(self):
        from features.club_blackjack_ui import show_hand

        store = BlackjackStore(self.cog.store.path)
        with patch("features.club_blackjack._new_deck", return_value=["8♦","2♥","6♦","7♦","8♠"]):
            hand = store.begin(1, 7, 45, 1)
        inter = self.interaction(46)
        with patch("features.club_table.render_table", side_effect=OSError("fixture")) as draw:
            await show_hand(inter, store, hand)
            draw.assert_not_called()
            inter.app_permissions = discord.Permissions(attach_files=True)
            with self.assertLogs("features.club_table", level="WARNING"):
                await show_hand(inter, store, hand)
            draw.assert_called_once_with(("2♥",), ("8♦", "6♦"), True, 2, 14)
        for call in inter.edit_original_response.await_args_list:
            self.assertEqual(call.kwargs["attachments"], [])
            self.assertIn("暗牌", call.kwargs["content"])
            self.assertNotIn("7♦", call.kwargs["content"])
        self.assertEqual(self.cog.store.balance(1, 7), 9)

    async def test_enter_hit_resume_and_stand_without_revealing_hole_card_or_double_charge(self):
        lobby = await self.open(20)
        self.assertIn("淨贏 1 倍", lobby["content"])
        click = self.interaction(21)
        await lobby["view"].enter.callback(click)
        modal = click.response.send_modal.call_args.args[0]
        modal.amount._value = "3"
        # Player 5+6 vs dealer 10+7. Player hits 9 to reach 20.
        cards = ["5♠", "10♥", "6♠", "7♦", "9♣"]
        cards += [rank+suit for suit in "♠♥♦♣" for rank in
                  ("A","2","3","4","5","6","7","8","9","10","J","Q","K") if rank+suit not in cards]
        submit = self.interaction(22)
        with patch("features.club_blackjack._new_deck", return_value=cards):
            await modal.on_submit(submit)
        opened = submit.edit_original_response.call_args.kwargs
        self.assertIn("暗牌", opened["content"])
        self.assertNotIn("7♦", opened["content"])
        self.assertEqual(self.cog.store.balance(1, 7), 7)
        hit = self.interaction(23)
        await opened["view"].hit.callback(hit)
        self.assertIn("20 點", hit.edit_original_response.call_args.kwargs["content"])
        stale = self.interaction(24)
        await opened["view"].stand.callback(stale)
        self.assertEqual(self.cog.store.balance(1, 7), 7)
        self.cog.blackjack = BlackjackStore(self.cog.store.path)
        resumed = await self.open(25)
        self.assertIn("20 點", resumed["content"])
        stand = self.interaction(26)
        await resumed["view"].stand.callback(stand)
        settled = stand.edit_original_response.call_args.kwargs
        self.assertIn("7♦", settled["content"])
        self.assertIn("+3", settled["content"])
        self.assertEqual(settled["allowed_mentions"].to_dict()["parse"], [])
        replay = self.interaction(28)
        await settled["view"].again.callback(replay)
        lobby = replay.edit_original_response.call_args.kwargs["view"]
        self.assertEqual(lobby.round_id, replay.id)
        self.assertIsNone(self.cog.blackjack.active(1, 7))
        await resumed["view"].stand.callback(self.interaction(27))
        self.assertEqual(self.cog.store.balance(1, 7), 13)

    async def test_stake_input_checks_owner_permission_and_amount_before_start(self):
        lobby = await self.open(28)
        click = self.interaction(29)
        await lobby["view"].enter.callback(click)
        modal = click.response.send_modal.call_args.args[0]
        for amount in ("0", "-5", "1.5"):
            modal.amount._value = amount
            inter = self.interaction(30)
            await modal.on_submit(inter)
            self.assertTrue(inter.response.send_message.call_args.kwargs["ephemeral"])
        modal.amount._value = "11"
        inter = self.interaction(31)
        await modal.on_submit(inter)
        self.assertTrue(inter.followup.send.call_args.kwargs["ephemeral"])
        modal.amount._value = "1"
        for attribute,value in (("roles", []), ("id", 8)):
            with patch.object(self.member, attribute, value):
                rejected = self.interaction(32)
                await modal.on_submit(rejected)
                self.assertTrue(rejected.response.send_message.call_args.kwargs["ephemeral"])
        self.assertIsNone(self.cog.blackjack.active(1, 7))
        self.assertEqual(self.cog.store.balance(1, 7), 10)
