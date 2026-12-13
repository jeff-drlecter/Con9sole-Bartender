"""Private message Apps → player card. Synthetic Discord transport and recognition storage."""
import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace as N
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

import discord

import config
from features import message_apps as apps, recognition
from quick_bar_fakes import interaction, member


class PlayerLikeUI(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(config, "GUILD_ID", 1))
        self.origin = interaction(can_send=False)
        self.origin.type = discord.InteractionType.application_command
        self.origin.permissions.read_message_history = True
        self.guild, self.channel = self.origin.guild, self.origin.channel
        self.viewer = member(self.origin.user.id, guild=self.guild)
        self.viewer.roles = [N(id=config.VERIFIED_ROLE_ID)]
        self.player = member(502, guild=self.guild)
        self.viewer.system = self.player.system = False
        self.people = {self.viewer.id: self.viewer, self.player.id: self.player}
        self.guild.fetch_member = AsyncMock(side_effect=lambda uid: self.people[uid])
        self.guild.fetch_roles = AsyncMock(return_value=self.viewer.roles)
        self.guild.fetch_channel = AsyncMock(return_value=self.channel)
        self.channel.permissions_for.return_value = discord.Permissions(view_channel=True, read_message_history=True)
        self.source = N(id=401, channel=self.channel, guild=self.guild, author=self.player,
                        content="private source", webhook_id=None)
        self.channel.fetch_message = AsyncMock(return_value=self.source)
        self.channel.send = AsyncMock()
        self.db = self.enterContext(patch.object(recognition, "STATS_DB",
            Path(self.enterContext(tempfile.TemporaryDirectory())) / "stats.db"))

    def mock_card(self):
        self.read = self.enterContext(patch("features.recognition.player_liked", return_value=False))
        self.write = self.enterContext(patch("features.recognition.set_player_like", return_value=True))
        self.render = self.enterContext(patch.object(apps, "shareable_card", new_callable=AsyncMock))
        self.render.return_value = (discord.Embed(title="card"), [])

    def click(self, user=None):
        i = interaction(user or self.origin.user, guild=self.guild, channel=self.channel, can_send=False)
        i.type = discord.InteractionType.component
        i.message.flags = discord.MessageFlags(ephemeral=True)
        i.permissions.read_message_history = True
        return i

    def card(self, i):
        payload = i.edit_original_response.await_args.kwargs
        self.assertEqual(payload["allowed_mentions"].to_dict(), {"parse": []})
        self.assertNotIn("private source", str(payload))
        self.channel.send.assert_not_awaited()
        i.followup.send.assert_not_awaited()
        view = payload["view"]
        self.addCleanup(view.stop)
        return view

    async def open_card(self):
        await apps.inspect_card(self.origin, self.source)
        return self.card(self.origin)

    async def test_card_updates_real_counts_in_place(self):
        self.player.display_name, self.player.joined_at, self.player.display_avatar = "Test", None, None
        recognition.add_work_like(1, config.PLAYTEST_FORUM_ID, 99, 10, 502)
        self.origin.client.get_cog.return_value = None
        view = await self.open_card()
        stale = await self.open_card()
        for expected in (1, 1, 0):
            i = self.click()
            i.client.get_cog.return_value = None
            await view.like.callback(i)
            current = self.card(i)
            embed = i.edit_original_response.await_args.kwargs["embed"]
            totals, = [f.value for f in embed.fields if f.name == "社群認同"]
            self.assertIn(f"玩家讚好 **{expected}** 人", totals)
            self.assertIn("作品獲讚 **1** 次", totals)
            view, stale = stale or current, None

    async def test_private_like_refresh_cancel_and_stale_double_click(self):
        self.mock_card()
        self.read.side_effect = [False, True, False]
        view = await self.open_card()
        self.origin.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.assertEqual([item.label for item in view.children], ["我的會員卡", "登記 ID", "讚好玩家", "開主選單"])
        self.assertEqual(str(view.like.emoji), "❤️")
        self.assertFalse(view.is_persistent())
        self.assertEqual(view.timeout, 14 * 60)
        self.assertIn("不會通知", self.origin.edit_original_response.await_args.kwargs["content"])
        first, duplicate = self.click(), self.click()
        await asyncio.gather(view.like.callback(first), view.like.callback(duplicate))
        first.response.defer.assert_awaited_once_with()
        duplicate.response.send_message.assert_awaited_once()
        self.write.assert_called_once_with(1, 10, 502, True)
        after = self.card(first)
        self.assertEqual(after.like.label, "已讚好・取消")
        self.assertNotEqual(after.like.custom_id, view.like.custom_id)
        self.render.assert_awaited_with(first.client.get_cog.return_value, 1, self.player, first, showcase=True)
        cancel = self.click()
        await after.like.callback(cancel)
        await view.like.callback(self.click())
        self.assertEqual(self.card(cancel).like.label, "讚好玩家")
        self.assertEqual(self.write.call_args_list, [call(1, 10, 502, True), call(1, 10, 502, False)])
        self.assertEqual(self.read.call_args_list, [call(1, 10, 502)] * 3)
        self.assertEqual(self.channel.fetch_message.await_args_list, [call(401)] * 3)
        self.assertEqual(self.render.await_count, 3)

    async def test_unverified_or_self_keep_existing_navigation_only(self):
        self.mock_card()
        self.origin.user.roles = self.viewer.roles
        self.viewer.roles = []
        self.assertNotIsInstance(await self.open_card(), apps.PlayerActions)
        self.viewer.roles = self.origin.user.roles
        self.source.author = self.viewer
        view = await self.open_card()
        self.assertEqual([item.custom_id for item in view.children],
                         ["member:my-card:v1", "member:my-ids:v1", "entry:menu:v2"])
        self.read.assert_not_called()
        self.write.assert_not_called()

    async def test_system_accounts_are_excluded_on_open_and_on_click(self):
        self.mock_card()
        for person in (self.viewer, self.player):
            view = await self.open_card()
            with patch.object(person, "system", True):
                self.assertNotIsInstance(await self.open_card(), apps.PlayerActions)
                i = self.click()
                await view.like.callback(i)
                self.assertNotIsInstance(self.card(i), apps.PlayerActions)
        self.write.assert_not_called()

    async def test_wrong_owner_channel_receipt_public_or_expired_denied(self):
        self.mock_card()
        view = await self.open_card()
        foreign, public, other = self.click(), self.click(), self.click()
        foreign.channel_id = 111
        public.message.flags = discord.MessageFlags()
        other.message.id = 501
        for i in (self.click(self.player), foreign, public, other):
            await view.like.callback(i)
            self.assertTrue(i.response.send_message.await_args.kwargs["ephemeral"])
            i.edit_original_response.assert_not_awaited()
        view.stop()
        await view.like.callback(self.click())
        self.assertEqual(self.channel.fetch_message.await_count, 1)
        self.write.assert_not_called()

    async def test_revoked_verification_or_history_deleted_or_forged_source_departed_target(self):
        self.mock_card()
        for obj, key, value in (
            (self.viewer, "roles", []),
            (self.viewer, "bot", True),
            (self.channel, "permissions_for", Mock(return_value=discord.Permissions(view_channel=True))),
            (self.channel, "fetch_message", AsyncMock(side_effect=OSError())),
            (self.source, "webhook_id", 552),
            (self.source, "id", 402),
            (self.source, "author", member(555, guild=self.guild)),
            (self.player, "bot", True),
            (self.guild, "fetch_member", AsyncMock(side_effect=[self.viewer, OSError()])),
            (self.guild, "fetch_member", AsyncMock(side_effect=[self.viewer, member(555, guild=self.guild)])),
        ):
            with self.subTest(field=key, value=value):
                view = await self.open_card()
                i = self.click()
                with patch.object(obj, key, value):
                    await view.like.callback(i)
                self.assertIsNone(i.edit_original_response.await_args.kwargs["embed"])
                self.assertNotIsInstance(self.card(i), apps.PlayerActions)
                self.write.assert_not_called()

    async def test_explicit_desired_state_on_second_card_already_liked_and_localization(self):
        self.mock_card()
        self.viewer.roles.append(N(id=42, managed=False, permissions=discord.Permissions.none(), name="語境偏好｜台灣"))
        view = await self.open_card()
        self.assertEqual(view.like.label, "給玩家按讚")
        self.write.return_value = False
        self.read.return_value = True
        i = self.click()
        await view.like.callback(i)
        self.write.assert_called_once_with(1, 10, 502, True)
        self.assertEqual(self.card(i).like.label, "已按讚・取消")

    async def test_storage_failure_never_assumes_unliked(self):
        self.mock_card()
        view = await self.open_card()
        self.write.side_effect = OSError()
        i = self.click()
        await view.like.callback(i)
        self.assertNotIsInstance(self.card(i), apps.PlayerActions)
        self.read.side_effect = OSError()
        self.assertNotIsInstance(await self.open_card(), apps.PlayerActions)
        self.write.assert_called_once()
