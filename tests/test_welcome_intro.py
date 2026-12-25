"""Exercise persistent Welcome clicks and the existing /社群入口 command offline."""
import sys
import unittest
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock, patch

import discord

import config
from cogs import member_entry as entry
from features import welcome_fc_pilot as pilot


OLD = ('entry:plan:v1', 'entry:language:v1', 'entry:menu:v1', 'entry:games:v1')
NEW = ('entry:menu:v2', 'entry:intro:v2', 'assistant:team:v1', 'assistant:card:v1')


def components(ids):
    return [N(children=[N(custom_id=value) for value in ids])]


class WelcomeIntroTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.module = N(open_intro=AsyncMock(), guide_payload=Mock())
        self.enterContext(patch.dict(sys.modules, {'features.assistant_intro': self.module}))
        self.bot = N(user=N(id=11), tree=Mock(), add_view=Mock())
        self.cog = entry.MemberEntry(self.bot)

    async def test_intro_persists_alongside_current_retired_and_pilot_controls(self):
        for active in (False, True):
            with self.subTest(active=active), patch.object(pilot, 'pilot_active', return_value=active):
                self.bot.add_view.reset_mock()
                await self.cog.cog_load()
                views = [call.args[0] for call in self.bot.add_view.call_args_list]
                buttons = [item for view in views for item in view.children]
                ids = [button.custom_id for button in buttons]
                for key in (*OLD, 'entry:games:v2', 'entry:verify:v1', pilot.BUTTON_ID, 'entry:intro:v2'):
                    self.assertEqual(ids.count(key), 1)
                intro = next(b for b in buttons if b.custom_id == 'entry:intro:v2')
                self.assertEqual(intro.label, '認識助手')
                self.assertTrue(intro.view.is_persistent())
                self.assertIn(pilot.BUTTON_ID, [b.custom_id for b in intro.view.children])
                interaction = N()
                await intro.callback(interaction)
                self.module.open_intro.assert_awaited_once_with(interaction)
                self.module.open_intro.reset_mock()

    def guide(self, ids=OLD):
        channel = Mock(spec=discord.TextChannel)
        channel.id, channel.name = 1570030381133205534, '📖｜bartender使用指南'
        message = N(id=1570705017378447401, jump_url='link', channel=channel, author=self.bot.user,
                    webhook_id=None, mentions=[], role_mentions=[], mention_everyone=False,
                    components=components(ids), edit=AsyncMock(return_value=N(jump_url='link')))
        channel.fetch_message.return_value = message
        member = Mock(spec=discord.Member)
        member.guild_permissions = discord.Permissions(manage_guild=True)
        interaction = N(guild_id=config.GUILD_ID, guild=N(fetch_member=AsyncMock(return_value=member)),
                        user=N(id=22), channel=channel, followup=N(send=AsyncMock()),
                        response=N(defer=AsyncMock(), send_message=AsyncMock()))
        return interaction, message

    async def install(self, interaction):
        await self.cog.install.callback(self.cog, interaction)

    async def test_guide_replaces_only_the_known_message_in_place_including_attachments(self):
        for ids in (OLD, NEW):
            with self.subTest(ids=ids):
                i, message = self.guide(ids)
                payload = dict(content='guide', embeds=[discord.Embed()], attachments=[Mock(spec=discord.File)],
                               view=Mock(), allowed_mentions=discord.AllowedMentions.none())
                self.module.guide_payload.return_value = payload
                await self.install(i)
                i.response.defer.assert_awaited_once_with(ephemeral=True)
                i.channel.fetch_message.assert_awaited_once_with(message.id)
                self.module.guide_payload.assert_called_once_with(i)
                self.module.guide_payload.reset_mock()
                message.edit.assert_awaited_once_with(**payload)
                i.channel.history.assert_not_called()
                i.channel.send.assert_not_awaited()
                self.assertTrue(i.followup.send.await_args.kwargs['ephemeral'])
                self.assertIn('link', i.followup.send.await_args.args[0])

    async def test_no_guide_write_on_drift_or_missing_message(self):
        for fault in ('missing', 'author', 'webhook', 'mentions', 'controls', 'duplicate', 'wrong_message', 'wrong_id', 'renamed'):
            with self.subTest(fault=fault):
                i, message = self.guide()
                if fault == 'missing':
                    i.channel.fetch_message.side_effect = discord.NotFound(N(status=404, reason='missing'), '')
                elif fault == 'author':
                    message.author = N(id=33)
                elif fault == 'webhook':
                    message.webhook_id = 44
                elif fault == 'mentions':
                    message.mentions = [i.user]
                elif fault == 'controls':
                    message.components = components(('entry:menu:v1',))
                elif fault == 'duplicate':
                    message.components = components((*NEW, NEW[0]))
                elif fault == 'wrong_message':
                    message.id += 1
                elif fault == 'wrong_id':
                    i.channel.id += 1
                else:
                    i.channel.name = '組隊與語音指南'
                await self.install(i)
                message.edit.assert_not_awaited()
                i.channel.history.assert_not_called()
                i.channel.send.assert_not_awaited()
                self.module.guide_payload.assert_not_called()
                self.assertTrue(i.followup.send.await_args.kwargs['ephemeral'])
                self.assertIn('未更新', i.followup.send.await_args.args[0])

    async def test_club_guide_rename_only_updates_the_original_bot_card(self):
        for same_id in (True, False):
            with self.subTest(same_id=same_id):
                i, message = self.guide(NEW)
                i.channel.name = '俱樂部指南'
                if not same_id:
                    i.channel.id += 1
                self.module.guide_payload.return_value = {'content': 'guide'}
                await self.install(i)
                if same_id:
                    i.channel.fetch_message.assert_awaited_once_with(message.id)
                    message.edit.assert_awaited_once_with(content='guide')
                else:
                    i.channel.fetch_message.assert_not_awaited()
                    message.edit.assert_not_awaited()
                i.channel.send.assert_not_awaited()
                i.channel.history.assert_not_called()
                self.assertTrue(i.followup.send.await_args.kwargs['ephemeral'])

    async def test_only_freshly_authorized_admin_can_update_the_guide(self):
        i, message = self.guide()
        i.guild.fetch_member.return_value.guild_permissions = discord.Permissions.none()
        await self.install(i)
        i.guild.fetch_member.assert_awaited_once_with(i.user.id)
        i.channel.fetch_message.assert_not_awaited()
        message.edit.assert_not_awaited()
        i.channel.send.assert_not_awaited()
        self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])

    async def test_other_guide_keeps_existing_controls(self):
        i, message = self.guide()
        i.channel.id, i.channel.name = 99, '如何加入不同遊戲分區'

        async def history(limit):
            yield message

        i.channel.history = history
        await self.install(i)
        self.module.guide_payload.assert_not_called()
        i.channel.fetch_message.assert_not_awaited()
        i.channel.send.assert_not_awaited()
        update = message.edit.await_args.kwargs
        self.assertEqual(update['content'], entry.ENTRY_COPY)
        self.assertNotIn('entry:intro:v2', [b.custom_id for b in update['view'].children])
