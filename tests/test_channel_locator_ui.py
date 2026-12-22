"""Exercise channel discovery through the ordinary member's private menu."""
import re
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import discord

import config
from cogs.menu import Menu
from features.language_preferences import ROLE_NAMES, menu_text
from features.menu_views import QuickBarView
from quick_bar_fakes import interaction, member


TALK = 1580883346966183936
NEWS = 1580883422228774983
GUIDE = 1580883424162480278


class ChannelLocatorMenuTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch("cogs.menu.init_stats_db"):
            self.cog = Menu(MagicMock())
        self.guild = MagicMock(spec=discord.Guild)
        self.guild.id = config.GUILD_ID
        self.guild.unavailable = False
        self.user = member(guild=self.guild)
        self.user._roles = []
        self.guild.get_member.side_effect = {self.user.id: self.user}.get
        self.channels = {}
        for channel_id, name, kind in (
            (TALK, "tft-吹水組隊💬", discord.ChannelType.text),
            (NEWS, "官方更新-tft📢", discord.ChannelType.news),
            (GUIDE, "tft-攻略情報庫🗂️", discord.ChannelType.forum),
        ):
            cls = discord.ForumChannel if kind == discord.ChannelType.forum else discord.TextChannel
            channel = MagicMock(spec=cls)
            channel.id, channel.name, channel.type = channel_id, name, kind
            channel.guild = self.guild
            channel.category_id = 1580883344453931161
            channel.jump_url = f"https://discord.com/channels/{config.GUILD_ID}/{channel_id}"
            channel.permissions_for.return_value = discord.Permissions(view_channel=True)
            self.channels[channel_id] = channel
        self.guild.get_channel.side_effect = self.channels.get

    def user_interaction(self):
        # The common interaction fake sets the guild ID to 1 on creation.
        event = interaction(user=self.user, guild=self.guild)
        event.guild_id = self.guild.id = config.GUILD_ID
        return event

    async def open_search(self, code="neutral"):
        self.user.roles = [SimpleNamespace(
            id=config.GUILD_ID, name="@everyone", managed=False, permissions=discord.Permissions.none()
        )]
        if code in ROLE_NAMES:
            self.user.roles.append(SimpleNamespace(
                id=42, name=ROLE_NAMES[code], managed=False, permissions=discord.Permissions.none()
            ))
        view = QuickBarView(self.cog)
        button = next(b for b in view.children if b.item.id == "menu_search")
        opened = self.user_interaction()
        await button.callback(opened)
        opened.response.send_modal.assert_awaited_once()
        opened.response.send_message.assert_not_called()
        opened.channel.send.assert_not_called()
        opened.followup.send.assert_not_called()
        return opened.response.send_modal.await_args.args[0]

    async def submit(self, modal, query, expected=()):
        modal.query._value = query
        event = self.user_interaction()
        await modal.on_submit(event)
        event.response.send_message.assert_awaited_once()
        reply = event.response.send_message.await_args
        self.assertIs(reply.kwargs["ephemeral"], True)
        self.assertEqual(reply.kwargs["allowed_mentions"].to_dict(), discord.AllowedMentions.none().to_dict())
        event.channel.send.assert_not_called()
        event.followup.send.assert_not_called()
        event.client.get_cog.assert_not_called()
        self.user.send.assert_not_called()
        message = reply.args[0]
        self.assertNotIn("<#", message)
        self.assertCountEqual(
            re.findall(r"https://discord\.com/channels/\d+/\d+", message),
            [f"https://discord.com/channels/{config.GUILD_ID}/{cid}" for cid in expected],
        )
        for cid, channel in self.channels.items():
            if cid == GUIDE:
                channel.create_thread.assert_not_called()
            else:
                channel.send.assert_not_called()
            if cid in expected:
                channel.permissions_for.assert_called_with(self.user)
            else:
                self.assertNotIn(channel.name, message)
                self.assertNotIn(str(cid), message)
        buttons = {b.custom_id: b.label for b in reply.kwargs["view"].children}
        self.assertIn("bartender:quick:menu_search", buttons)
        self.assertNotIn("bartender:quick:admin_tool", buttons)
        return message, buttons

    async def test_tft_destinations_across_wording_preferences(self):
        for code in ("hk", "tw", "neutral"):
            with self.subTest(code=code):
                message, _ = await self.submit(await self.open_search(code), "TFT", (TALK, NEWS, GUIDE))
                self.assertIn("吹水組隊" if code == "hk" else "聊天組隊", message)

    async def test_rename_between_open_and_submit_keeps_both_queries_private(self):
        modal = await self.open_search("hk")
        self.channels[TALK].name = "tft-聊天組隊💬"
        message, _ = await self.submit(modal, "TFT 吹水組隊", (TALK,))
        self.assertIn("[聊天組隊]", message)
        await self.submit(await self.open_search(), "聊天組隊 TFT", (TALK,))
        modal = await self.open_search()
        self.channels[TALK].permissions_for.return_value = discord.Permissions.none()
        self.assertEqual(await self.submit(modal, "TFT 聊天組隊"),
                         await self.submit(await self.open_search(), "zzunknown123"))

    async def test_specific_destination(self):
        for query, cid in (("TFT 攻略", GUIDE), ("TFT 更新", NEWS)):
            with self.subTest(query=query):
                await self.submit(await self.open_search(), query, (cid,))

    async def test_only_visible_destinations(self):
        self.channels[NEWS].permissions_for.return_value = discord.Permissions.none()
        await self.submit(await self.open_search(), "TFT", (TALK, GUIDE))

    async def test_revocation_after_open_looks_like_no_match(self):
        miss = await self.submit(await self.open_search(), "zzunknown123")
        modal = await self.open_search()
        for channel in self.channels.values():
            channel.permissions_for.return_value = discord.Permissions.none()
        self.assertEqual(await self.submit(modal, "TFT"), miss)

    async def test_member_missing_at_submit_looks_like_no_match(self):
        miss = await self.submit(await self.open_search(), "zzunknown123")
        modal = await self.open_search()
        self.guild.get_member.side_effect = None
        self.guild.get_member.return_value = None
        self.assertEqual(await self.submit(modal, "TFT"), miss)

    async def test_function_search_keeps_private_localized_navigation(self):
        for code, query in (("hk", "搵隊友"), ("tw", "找隊友"), ("neutral", "約局")):
            with self.subTest(code=code):
                message, buttons = await self.submit(await self.open_search(code), query)
                label = menu_text("搵隊友／約局", code)
                self.assertEqual(buttons["bartender:quick:squad_plans"], label)
                self.assertIn(label, message)
