"""Offline replay of the two private Helper buttons after category migration."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import config
import test_central_voice as sdk
from cogs.helper_sandbox import HelperPanel, HelperSandbox, ROOM_ID
from core.helper_access import source_for
from core.helper_dashboard import dashboard_embed
from core.helper_detection import DetectionStore


class CentralHelperTests(unittest.IsolatedAsyncioTestCase):
    create_payload = sdk.CentralVoiceTests.create_payload

    def setUp(self):
        sdk.CentralVoiceTests.setUp(self)
        self.helper = HelperSandbox(self.cog.bot)
        self.helper.enabled = True
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.helper.store = DetectionStore(Path(folder) / "helper.db")
        self.enterContext(patch.object(config, "HELPER_ROLE_IDS", (sdk.A.role_id,)))
        self.guild.default_role._permissions |= discord.Permissions(read_message_history=True).value
        self.chat = self.guild.get_channel(sdk.A.chat_id)
        self.chat.name = "renamed"
        self.user.joined_at = datetime.now(timezone.utc) - timedelta(days=1)
        self.home = self.helper.channel = discord.TextChannel(
            guild=self.guild, state=self.state, data=sdk.channel(ROOM_ID, 0))
        self.channels = {ch.id: ch for ch in [*self.guild.channels, self.home]}
        self.enterContext(patch.object(discord.Guild, "fetch_channel",
                                      AsyncMock(side_effect=self.channels.__getitem__)))
        self.enterContext(patch.object(discord.Guild, "fetch_channels",
                                      AsyncMock(side_effect=lambda: self.guild.channels)))
        self.panel = HelperPanel(self.helper)

    def guide(self):
        forum = MagicMock(spec=discord.ForumChannel, guild=self.guild, nsfw=False)
        forum.id = min(config.GAME_GUIDE_FORUM_IDS)
        forum.category_id = 1585962097852809239
        forum.category = NS(id=forum.category_id, name="攻略庫")
        forum.permissions_for = self.chat.permissions_for
        thread = MagicMock(spec=discord.Thread, guild=self.guild, id=600,
                           parent_id=forum.id, type=discord.ChannelType.public_thread)
        thread.parent = forum
        thread.name = "攻略求助"
        thread.permissions_for = self.chat.permissions_for
        self.channels.update({forum.id: forum, thread.id: thread})
        return thread

    async def post(self, channel, mid):
        msg = NS(id=mid, guild=self.guild, channel=channel, content="請教如何加入？",
                 author=self.user, created_at=datetime.now(timezone.utc), reference=None,
                 jump_url=f"https://example.invalid/{mid}")
        self.enterContext(patch.object(type(channel), "fetch_message", AsyncMock(return_value=msg),
                                      create=True))
        await self.helper.on_message(msg)

    async def click(self, button):
        i = NS(guild=self.guild, guild_id=self.guild.id, channel_id=ROOM_ID, user=self.user,
               data={"custom_id": button.custom_id}, followup=NS(send=AsyncMock()),
               response=NS(is_done=lambda: False, send_message=AsyncMock(), defer=AsyncMock()))
        self.assertTrue(await self.panel.interaction_check(i))
        await button.callback(i)
        i.followup.send.assert_awaited_once()
        args = i.followup.send.await_args.kwargs
        self.assertTrue(args["ephemeral"])
        self.assertEqual(args["allowed_mentions"].to_dict(), {"parse": []})
        return args["embed"].fields

    async def test_private_buttons_and_gated_sources(self):
        await sdk.CentralVoiceTests.transition(self, sdk.A.hub_id)
        room = self.guild.get_channel(501)
        self.assertFalse(self.helper.is_game(self.guild.get_channel(sdk.A.hub_id)))
        event = self.guild._update_voice_state(dict(user_id="7"), room.id)
        await self.helper.on_voice_state_update(*event)
        self.assertIn(room.id, self.helper.window.voice_started)
        thread = self.guide()
        await self.post(self.chat, 5000)
        await self.post(thread, thread.id)
        fields = await self.click(self.panel.live)
        self.assertIn("**TFT** · 1 人／1 則", fields[1].value)
        self.assertIn(room.jump_url, fields[2].value)
        self.assertIn("近期加入", fields[3].value)
        pending = await self.click(self.panel.manage)
        self.assertEqual(sum("待確認" in f.name for f in pending), 2)
        self.chat._fill_overwrites(sdk.channel(
            self.chat.id, 0, grants=[sdk.grant(self.guild.id, read_message_history=False)]))
        fields = await self.click(self.panel.live)
        self.assertNotIn(self.chat.jump_url, fields[1].value)
        self.assertNotIn("近期加入", fields[3].value)
        self.assertFalse(any("待確認" in f.name for f in await self.click(self.panel.manage)))
        self.assertFalse(any("1 人" in f.value for f in dashboard_embed(self.helper).fields[:2]))
        self.assertNotIn(room.jump_url, str(self.helper.live_embed(self.guild.get_member(8)).to_dict()))

    async def test_separate_games_and_unknown_or_misplaced_sources(self):
        other = self.guild.get_channel(sdk.B.chat_id)
        for channel in (self.chat, other):
            await self.post(channel, 900 + channel.id)
        for fields in (dashboard_embed(self.helper).fields, self.helper.live_embed(self.user).fields):
            for label in ("TFT", "FC"):
                self.assertIn(f"**{label}** · 1 人／1 則", fields[0].value)
        self.chat.category.name = "hidden"
        self.assertFalse(self.helper.help_source(self.chat))
        self.chat.category.name = "聊天組隊"
        other.category_id = 401
        self.guild.get_channel(sdk.A.hub_id).name = config.TEMP_VC_HUB_NAME
        self.assertFalse(self.helper.is_game(other))
        self.chat.nsfw = True
        self.assertFalse(self.helper.help_source(self.chat))
        self.chat.nsfw = False
        self.chat.id = 1001
        self.chat.name = "tft-聊天組隊"
        self.assertFalse(self.helper.help_source(self.chat))

    async def test_fresh_thread_parent_and_allowlist(self):
        thread = self.guide()
        self.assertTrue(self.helper.help_source(thread))
        thread.type = discord.ChannelType.private_thread
        self.assertFalse(self.helper.help_source(thread))
        thread.type = discord.ChannelType.public_thread
        moved = self.guide().parent
        moved.category_id = 401
        self.channels[thread.id] = thread
        self.assertIsNone(await source_for(self.helper, self.guild, self.user, thread.id))
        self.channels[thread.parent_id] = thread.parent
        thread.parent.nsfw = True
        self.assertFalse(self.helper.help_source(thread))
        thread.parent.nsfw = False
        thread.parent.id = 1002
        thread.parent_id = 1002
        self.assertFalse(self.helper.help_source(thread))

    async def test_voice_registry_and_legacy_hubs(self):
        await sdk.CentralVoiceTests.transition(self, sdk.A.hub_id)
        room = self.guild.get_channel(501)
        self.assertTrue(self.helper.is_game(room))
        sdk.utils.TEMP_VC_CHATS[room.id] = sdk.B.chat_id
        self.assertFalse(self.helper.is_game(room))
        room.name = config.TEMP_VC_HUB_NAME
        fake = discord.TextChannel(guild=self.guild, state=self.state,
                                   data=sdk.channel(800, 0, sdk.LAYOUT.active_category_id))
        fake.name = "聊天組隊"
        self.assertFalse(self.helper.help_source(fake))
        legacy_hub = discord.VoiceChannel(guild=self.guild, state=self.state,
                                         data=sdk.channel(801, 2, 900))
        legacy_hub.name = config.TEMP_VC_HUB_NAME
        self.guild._add_channel(legacy_hub)
        self.guild._add_channel(discord.CategoryChannel(
            guild=self.guild, state=self.state, data=sdk.channel(900, 4)))
        fake.category_id = 900
        self.assertTrue(self.helper.help_source(fake))
        self.chat.category_id = 900
        self.assertFalse(self.helper.is_game(self.chat))

    async def test_original_pair_survives_until_either_endpoint_moves(self):
        hub = self.guild.get_channel(sdk.A.hub_id)
        hub.name = config.TEMP_VC_HUB_NAME
        self.chat.name = "tft-聊天組隊"
        hub.category_id = self.chat.category_id = sdk.A.route_id
        await self.post(self.chat, 5001)
        fields = await self.click(self.panel.live)
        self.assertIn(self.chat.jump_url, fields[1].value)
        self.assertIn("1 人／1 則", dashboard_embed(self.helper).fields[0].value)
        self.assertTrue(any("待確認" in f.name for f in await self.click(self.panel.manage)))
        hub.category_id = sdk.LAYOUT.hub_category_id
        self.assertFalse(self.helper.help_source(self.chat))
        self.assertNotIn(self.chat.jump_url, (await self.click(self.panel.live))[1].value)
        self.assertFalse(any("待確認" in f.name for f in await self.click(self.panel.manage)))
