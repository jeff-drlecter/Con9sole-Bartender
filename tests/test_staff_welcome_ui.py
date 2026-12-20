import unittest
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock

import discord
from discord.ext import commands

import config
from cogs.welcome_log import WelcomeLog
from features import staff_welcome_ui as ui
from features.welcome_verification import CheckFailed, StaffGrant


class StaffWelcomeUITests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.message = N(id=1234, channel=N(id=config.WELCOME_CHANNEL_ID))
        self.member = N(id=9981, name='test_player', display_name='Player @everyone')
        self.service = N(staff_candidate=AsyncMock(return_value=self.member),
                         staff_grant=AsyncMock(return_value=StaffGrant(self.member, None)))

    def click(self, user=40):
        return N(user=N(id=user), guild_id=config.GUILD_ID, channel_id=self.message.channel.id,
                 client=N(get_cog=MagicMock(return_value=N(verification=self.service))),
                 response=N(defer=AsyncMock(), send_message=AsyncMock(), edit_message=AsyncMock()),
                 edit_original_response=AsyncMock())

    async def open(self):
        i = self.click()
        command = WelcomeLog(i.client).verify_newcomer
        await command.callback(i, self.message)
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        kwargs = i.edit_original_response.await_args.kwargs
        self.assertEqual(kwargs['allowed_mentions'].to_dict(), discord.AllowedMentions.none().to_dict())
        return kwargs

    async def test_guild_message_command_permissions_and_reload(self):
        guild = discord.Object(config.GUILD_ID)
        async with commands.Bot(command_prefix='!', intents=discord.Intents.none()) as bot:
            for _ in range(2):
                await bot.add_cog(WelcomeLog(bot))
                kind = discord.AppCommandType.message
                command = bot.tree.get_command(ui.COMMAND, guild=guild, type=kind)
                self.assertIsNotNone(command)
                serialized = command.to_dict(bot.tree)
                self.assertEqual(serialized['type'], kind.value)
                self.assertEqual(int(serialized['default_member_permissions']),
                                 discord.Permissions(manage_guild=True).value)
                self.assertIsNone(bot.tree.get_command(ui.COMMAND, type=kind))
                await bot.remove_cog('WelcomeLog')
                self.assertIsNone(bot.tree.get_command(ui.COMMAND, guild=guild, type=kind))

    async def test_private_confirmation_binds_actor_target_and_original_card(self):
        kwargs = await self.open()
        for value in ('Player', 'test', str(self.member.id)):
            self.assertIn(value, kwargs['content'])
        self.service.staff_grant.assert_not_awaited()
        view = kwargs['view']
        stranger = self.click(99)
        await view.confirm.callback(stranger)
        stranger.response.send_message.assert_awaited_once()
        self.assertTrue(stranger.response.send_message.await_args.kwargs['ephemeral'])
        self.service.staff_grant.assert_not_awaited()
        actor = self.click()
        await view.confirm.callback(actor)
        self.service.staff_grant.assert_awaited_once_with(actor, self.message.id, self.member.id)
        actor.response.defer.assert_awaited_once_with()
        self.assertIsNone(actor.edit_original_response.await_args.kwargs['view'])
        await view.confirm.callback(self.click())
        self.assertEqual(self.service.staff_grant.await_count, 1)

    async def test_cancellation_expired_confirmation_or_rejected_preview_has_no_write(self):
        for cancel in (True, False):
            view = (await self.open())['view']
            if cancel:
                await view.cancel.callback(self.click())
            else:
                view.stop()
            await view.confirm.callback(self.click())
        self.service.staff_candidate.side_effect = CheckFailed('請交管理員覆核。')
        denied = await self.open()
        self.assertIsNone(denied['view'])
        self.assertIn('管理員覆核', denied['content'])
        self.service.staff_grant.assert_not_awaited()

    async def test_stale_permission_failure_removes_private_controls(self):
        view = (await self.open())['view']
        self.service.staff_grant.side_effect = CheckFailed('請重新核對權限。')
        actor = self.click()
        await view.confirm.callback(actor)
        self.assertEqual(actor.edit_original_response.await_args.kwargs['content'], '請重新核對權限。')
        self.assertIsNone(actor.edit_original_response.await_args.kwargs['view'])
        self.assertTrue(view.is_finished())
