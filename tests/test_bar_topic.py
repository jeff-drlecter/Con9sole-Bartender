from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import config
from cogs.menu import Menu
from features.bar_navigation import BarNavigation
from features.bar_topic import daily_topic
from features.menu_actions import open_quick_bar_menu
from features.participation_fix import OFF_TOPIC
from quick_bar_fakes import interaction, member


def role(role_id, name):
    return N(id=role_id, name=name, managed=False, permissions=discord.Permissions.none())


class BarTopicTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch('config.GUILD_ID', 1))
        self.enterContext(patch('features.menu_actions.record_usage', new=AsyncMock()))
        self.hint = self.enterContext(patch('features.menu_actions.add_member_hint', new=AsyncMock()))
        self.menu = Menu.__new__(Menu)
        self.menu.bot = MagicMock()
        self.menu.bot.get_cog.return_value = self.menu
        self.menu._enforce_command_cooldown = AsyncMock(return_value=True)

    def setup_menu(self, locale='香港'):
        i = interaction()
        i.type = discord.InteractionType.application_command
        i.client = self.menu.bot
        i.guild.unavailable = False
        i.user.pending = False
        i.user.roles = [role(OFF_TOPIC, 'off-topic')]
        if locale:
            i.user.roles.append(role(22, '語境偏好｜' + locale))
        i.guild.get_member.return_value = i.user
        target = MagicMock(spec=discord.TextChannel)
        target.id, target.type, target.guild = config.PUBLIC_CHAT_CHANNEL_ID, discord.ChannelType.text, i.guild
        target.name, target.category_id, target.nsfw = '公海吹水', 7, False
        target.jump_url = f'https://discord.com/channels/1/{target.id}'
        target.permissions_for.return_value = discord.Permissions(view_channel=True, send_messages=True)
        i.guild.get_channel.return_value = target
        return i, target

    async def open(self, i):
        await Menu.menu.callback(self.menu, i)
        i.response.send_message.assert_awaited_once()
        result = i.response.send_message.await_args.kwargs
        self.assertTrue(result['ephemeral'])
        i.followup.send.assert_not_called()
        i.channel.send.assert_not_called()
        i.user.add_roles.assert_not_called()
        i.guild.fetch_member.assert_not_called()
        return result

    def hidden(self, result):
        self.assertFalse(any('吹兩句' in f.name or '聊兩句' in f.name for f in result['embed'].fields))
        self.assertNotIn(str(config.PUBLIC_CHAT_CHANNEL_ID), str(result['view'].to_components()))

    async def test_command_link_only_and_regional_copy(self):
        for locale in ('香港', '台灣', None):
            i, target = self.setup_menu(locale)
            result = await self.open(i)
            hk = locale == '香港'
            field = result['embed'].fields[-1]
            self.assertIn('吹兩句 (Beta)' if hk else '聊兩句 (Beta)', field.name)
            self.assertEqual(field.value, daily_topic(hk))
            self.assertNotIn('@', field.value)
            button = result['view'].children[-1]
            self.assertEqual(button.label, '去綜合閒聊傾吓' if hk else '前往綜合閒聊')
            self.assertEqual(button.url, target.jump_url)
            self.assertNotIn('custom_id', button.to_component_dict())
            self.assertLessEqual(len(result['view'].to_components()), 5)
            target.permissions_for.assert_called_with(i.user)
            target.send.assert_not_called()
            target.history.assert_not_called()

    def test_hong_kong_midnight(self):
        start = datetime(2026, 12, 19, 16, tzinfo=timezone.utc)
        for hk in (True, False):
            self.assertEqual(daily_topic(hk, start), daily_topic(hk, start + timedelta(days=1, seconds=-1)))
            self.assertNotEqual(daily_topic(hk, start), daily_topic(hk, start + timedelta(days=1)))

    async def test_unknown_or_ineligible_hidden(self):
        for case in ('role', 'namesake', 'bot', 'pending', 'unavailable', 'missing', 'other server',
                     'other channel', 'thread', 'read only', 'hidden', 'unknown', 'error', 'no member'):
            with self.subTest(case=case):
                i, target = self.setup_menu()
                if case == 'role':
                    i.user.roles = []
                elif case == 'namesake':
                    i.user.roles[0].id = 7
                elif case in ('bot', 'pending'):
                    setattr(i.user, case, True)
                elif case == 'unavailable':
                    i.guild.unavailable = True
                elif case == 'missing':
                    i.guild.get_channel.return_value = None
                elif case == 'other server':
                    target.guild = N(id=2)
                elif case == 'other channel':
                    target.id = 101
                elif case == 'thread':
                    target.type = discord.ChannelType.public_thread
                elif case == 'read only':
                    target.permissions_for.return_value.send_messages = False
                elif case == 'hidden':
                    target.permissions_for.return_value.view_channel = False
                elif case == 'unknown':
                    target.permissions_for.return_value = None
                elif case == 'error':
                    target.permissions_for.side_effect = RuntimeError()
                else:
                    i.guild.get_member.return_value = None
                self.hidden(await self.open(i))

    async def test_return_revalidates_after_hint_without_new_message(self):
        i, target = self.setup_menu()
        i.type = discord.InteractionType.component
        i.message = N(id=222, flags=discord.MessageFlags(ephemeral=True), interaction_metadata=N(user=i.user))
        i.response.type = discord.InteractionResponseType.deferred_message_update
        bar = BarNavigation(i)
        view = discord.ui.View()
        bar.add_back(view)

        async def revoke(*args, **kwargs):
            current = member(i.user.id, guild=i.guild)
            current.pending = False
            i.guild.get_member.return_value = current

        self.hint.side_effect = revoke
        await view.children[0].callback(i)
        i.edit_original_response.assert_awaited_once()
        self.assertEqual(bar.message_id, 222)
        self.hidden(i.edit_original_response.await_args.kwargs)
        i.followup.send.assert_not_called()
        i.response.send_message.assert_not_called()

    async def test_public_bar_unchanged(self):
        i, target = self.setup_menu()
        await open_quick_bar_menu(self.menu, i, ephemeral=False)
        self.hidden(i.response.send_message.await_args.kwargs)
        target.permissions_for.assert_not_called()
