"""Offline member and admin flows for the single opt-in landing card."""
import asyncio
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import config
from cogs.member_entry import MemberEntry
from features import ai_entry as ai
from quick_bar_fakes import interaction


class EntryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(ai, 'RECEIPT', Path(tmp) / 'binding.json'))
        self.enterContext(patch.object(config, 'GUILD_ID', 1))
        self.guild = MagicMock(spec=discord.Guild)
        self.guild.id = 1
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.name = '🤖｜ai-助手'
        self.channel.category_id = ai.SERVICE
        self.channel.type = discord.ChannelType.text
        self.channel.is_nsfw.return_value = False
        self.channel.overwrites_for.return_value = discord.PermissionOverwrite(
            view_channel=False, send_messages=False, create_private_threads=False,
            create_public_threads=False, send_messages_in_threads=False)
        self.reader = MagicMock(spec=discord.Role)
        self.reader.id, self.reader.tags, self.reader.managed = 36, None, False
        self.channel.overwrites = {self.reader: discord.PermissionOverwrite(view_channel=True)}
        self.i = i = interaction(guild=self.guild, channel=self.channel, can_send=False)
        self.channel.guild = self.guild
        i.channel_id = self.channel.id
        self.channel.permissions_for.return_value = discord.Permissions(
            view_channel=True, read_message_history=True, send_messages=True)
        i.type = discord.InteractionType.component
        self.bot = i.client = MagicMock()
        self.bot.user.id = 41
        self.cog = MemberEntry(self.bot)
        i.user.pending = False
        i.user.roles = [NS(id=config.VERIFIED_ROLE_ID)]
        i.user.guild_permissions = discord.Permissions(manage_guild=True)
        self.guild.fetch_member = AsyncMock(return_value=i.user)
        self.guild.get_channel.return_value = self.channel
        self.card = i.message
        self.card.webhook_id = None
        self.card.flags = discord.MessageFlags()
        self.card.author = self.bot.user
        self.card.channel = self.channel
        self.card.components = [discord.ActionRow(row) for row in ai.Entry().to_components()]
        self.channel.send.return_value = self.card
        self.channel.history.return_value.__aiter__.return_value = []
        self.wallet = object()
        self.ready = self.enterContext(patch.object(ai, "ready_wallet", return_value=self.wallet))
        self.checkin = MagicMock(spec=discord.TextChannel)
        self.checkin.guild, self.checkin.id = self.guild, config.DAILY_CHECKIN_CHANNEL_ID
        self.checkin.permissions_for = self.channel.permissions_for
        self.checkin.overwrites = dict(self.channel.overwrites)
        self.fetch = self.enterContext(patch.object(ai, 'fresh_channel', new=AsyncMock(
            side_effect=lambda g, cid: (self.channel if cid == 100 else self.checkin, None))))
        self.access = self.enterContext(patch.object(ai, 'fresh_access', new=AsyncMock(
            return_value=(i.user, self.channel))))
        self.resolve = self.enterContext(patch.object(ai.Source, 'resolve', new=AsyncMock(
            return_value=(i.user, self.channel, self.card))))

    def bind(self):
        ai.atomic_write_json(ai.RECEIPT, dict(guild=1, channel=100, message=self.card.id))
        self.i.user.guild_permissions = discord.Permissions.none()
        self.channel.permissions_for.return_value.send_messages = False

    async def install(self):
        await self.cog.install.callback(self.cog, self.i, ai_channel='100')

    async def test_install_twice_and_restart(self):
        await asyncio.gather(self.install(), self.install())
        self.channel.send.assert_awaited_once()
        self.assertEqual(ai.binding(), (100, self.card.id))
        opts = self.channel.send.await_args.kwargs
        self.assertTrue(opts['silent'])
        self.assertFalse(opts['allowed_mentions'].to_dict()['parse'])
        self.assertNotIn('<@', ai.COPY)
        self.assertIn('暫未開放', ai.COPY)
        self.assertTrue(opts['view'].is_persistent())
        restarted = MemberEntry(self.bot)
        await restarted.cog_load()
        views = [call.args[0] for call in self.bot.add_view.call_args_list]
        for control in opts['view'].children:
            self.assertEqual(sum(b.custom_id == control.custom_id for view in views for b in view.children), 1)
        self.channel.send.assert_awaited_once()

    async def test_failed_delivery_never_retries(self):
        self.channel.send.side_effect = OSError('unknown result')
        await self.install()
        self.assertIsNone(ai.binding())
        self.assertTrue(ai.RECEIPT.exists())
        await self.install()
        self.channel.send.assert_awaited_once()

    async def test_closed_installation(self):
        self.assertEqual(await ai.install(self.i, '999'), ai.CHECK)
        for obj, key, value in (
            (self.channel, 'category_id', 2), (self.channel, 'name', '俱樂部指南'),
            (self.i.user, 'guild_permissions', discord.Permissions.none()),
            (self.channel.overwrites_for, 'return_value', discord.PermissionOverwrite()),
            (self.channel.overwrites_for, 'return_value', discord.PermissionOverwrite(
                view_channel=False, send_messages=False, create_public_threads=False, send_messages_in_threads=False)),
            (self.channel, 'overwrites', {discord.Object(501): discord.PermissionOverwrite(send_messages=True)}),
            (self.ready, 'return_value', None),
        ):
            with self.subTest(key=key):
                old = getattr(obj, key)
                setattr(obj, key, value)
                try:
                    await self.install()
                finally:
                    setattr(obj, key, old)
        self.channel.history.return_value.__aiter__.return_value = [self.card]
        await self.install()
        self.channel.send.assert_not_called()
        self.assertFalse(ai.RECEIPT.exists())

    async def test_disabled_clicks_never_open_input(self):
        view = self.cog.ai_actions
        for b in (view.new, view.history):
            self.assertTrue(b.disabled)
            await b.callback(self.i)
            self.assertTrue(self.i.response.send_message.await_args.kwargs['ephemeral'])
        self.i.response.send_modal.assert_not_called()
        self.resolve.assert_not_called()
        self.ready.assert_not_called()

    async def test_install_requires_matching_checkin_audience(self):
        for obj, attr, value in (
            (self.checkin, 'overwrites', {}),
            (self.reader, 'managed', True),
            (self.channel, 'overwrites', {discord.Object(91): discord.PermissionOverwrite(view_channel=True)}),
            (self.checkin, 'overwrites', {**self.checkin.overwrites,
                                         discord.Object(91): discord.PermissionOverwrite(view_channel=False)}),
        ):
            with patch.object(obj, attr, value):
                await self.install()
        self.channel.send.assert_not_called()
        self.channel.history.assert_not_called()
        self.assertFalse(ai.RECEIPT.exists())

    async def test_added_controls_and_legacy_channel_are_rejected(self):
        self.bind()
        self.card.components.append(discord.ActionRow({"type": 1, "components": []}))
        self.assertIsNone(await ai.authorized(self.i))
        with patch.object(config, 'GUIDE_CHANNEL_ID', 100):
            self.assertFalse(ai.destination(self.channel, 100))

    async def test_wrong_origin_or_lost_access(self):
        self.bind()
        for obj, attr, bad in (
            (self.i, 'guild_id', 2), (self.i, 'channel_id', 123),
            (self.i.user, 'roles', []), (self.i.user, 'pending', True),
            (self.channel, 'category_id', 8), (self.card, 'id', 80),
            (self.card, 'webhook_id', 11), (self.card, 'author', NS(id=72)),
            (self.card, 'components', []), (self.card, 'flags', discord.MessageFlags(ephemeral=True)),
            (self.channel.permissions_for, 'return_value', discord.Permissions.none()),
            (self.resolve, 'side_effect', ai.SourceUnavailable()),
        ):
            with self.subTest(attr=attr), patch.object(obj, attr, bad):
                self.assertIsNone(await ai.authorized(self.i))
        self.card.edit.assert_not_called()
        self.channel.send.assert_not_called()

    async def test_public_wallet_only_offers_private_button(self):
        self.bind()
        called = []
        read = AsyncMock()
        def button(wallet, owner, **kw):
            called.append((wallet, owner))
            return NS(callback=read)
        with patch.dict(sys.modules, {'features.member_wallet': NS(WalletButton=button)}):
            await self.cog.ai_actions.wallet.callback(self.i)
            self.assertFalse(called)
            view = self.i.edit_original_response.await_args.kwargs['view']
            second = interaction(user=self.i.user, guild=self.guild, channel=self.channel)
            second.type = discord.InteractionType.component
            second.channel_id = self.channel.id
            second.client = self.bot
            second.message.flags = discord.MessageFlags(ephemeral=True)
            for obj, key, value in (
                (self.checkin, 'permissions_for', MagicMock(return_value=discord.Permissions.none())),
                (second, 'user', NS(id=987)),
                (second.message, 'flags', discord.MessageFlags()),
                (self.resolve, 'side_effect', ai.SourceUnavailable()),
                (self.ready, 'return_value', object()),
                (self.card, 'webhook_id', 1),
            ):
                with self.subTest(key=key):
                    previous = getattr(obj, key)
                    setattr(obj, key, value)
                    second.response.send_message.reset_mock()
                    try:
                        await view.balance.callback(second)
                        self.assertFalse(called)
                        second.response.send_message.assert_awaited_once()
                        self.assertTrue(second.response.send_message.await_args.kwargs['ephemeral'])
                    finally:
                        setattr(obj, key, previous)
            await view.balance.callback(second)
            read.assert_awaited_once_with(second)
        self.assertEqual(called, [(self.wallet, self.i.user.id)])
        self.i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.assertEqual(self.i.edit_original_response.await_args.kwargs['view'].children[0].label, '查看餘額')
        self.channel.send.assert_not_called()
        self.card.edit.assert_not_called()
        self.i.response.edit_message.assert_not_called()

    async def test_boost_is_private_and_guide_requires_visibility(self):
        self.assertEqual(ai.guide_hint(self.i, 'hk'), '')
        self.bind()
        self.assertIn('<#100>', ai.guide_hint(self.i, 'hk'))
        self.assertIn('會員中心', ai.guide_hint(self.i, 'tw'))
        await self.cog.ai_actions.boost.callback(self.i)
        self.i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.assertIn('Booster 福利', self.i.edit_original_response.await_args.kwargs['content'])
        self.channel.permissions_for.return_value.view_channel = False
        self.assertEqual(ai.guide_hint(self.i, 'tw'), '')
        self.channel.send.assert_not_called()
