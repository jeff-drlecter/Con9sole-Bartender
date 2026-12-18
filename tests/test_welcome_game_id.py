"""Synthetic clicks on the persistent Welcome button and its private response."""
import sqlite3
from types import SimpleNamespace as N
import unittest
from unittest.mock import AsyncMock, patch

import discord

import config
from cogs.member_entry import MemberEntryView
from core.squad_modes import TFT
from features import game_id_ui, game_ids, welcome_verification as verification
from features.language_preferences import ROLE_NAMES


class WelcomeGameIDTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.service = verification.WelcomeVerification()
        self.service.change = AsyncMock(return_value=verification.GRANTED)
        self.has_id = self.enterContext(patch.object(game_ids, 'has_provider', create=True, return_value=False))
        self.open = self.enterContext(patch.object(game_id_ui, 'open_provider', create=True, new_callable=AsyncMock))

    def click(self, *names):
        roles = [N(name=name, managed=False, permissions=discord.Permissions.none()) for name in names]
        return N(guild_id=config.GUILD_ID, guild=N(id=config.GUILD_ID), channel_id=config.WELCOME_CHANNEL_ID,
                 channel=N(permissions_for=lambda _: discord.Permissions(view_channel=True, read_message_history=True)),
                 user=N(id=21, roles=roles, bot=False), client=N(get_cog=lambda _: N(verification=self.service)),
                 message=N(flags=N(ephemeral=True)), edit_original_response=AsyncMock(),
                 response=N(defer=AsyncMock(), send_message=AsyncMock(), edit_message=AsyncMock()))

    async def verify(self, *names):
        i = self.click(*names)
        i.message.flags.ephemeral = False
        public = MemberEntryView(welcome=True)
        await public.children[-1].callback(i)
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        i.response.edit_message.assert_not_awaited()
        self.assertFalse(any('Riot' in item.label for item in public.children))
        reply = i.edit_original_response.await_args.kwargs
        return reply['content'], reply['view']

    async def test_optional_setup_after_verification_only(self):
        body, view = await self.verify(TFT)
        self.has_id.assert_called_once_with(config.GUILD_ID, 21, 'riot')
        self.assertIn('同場雙方同意', body)
        self.assertIn('名稱#標籤', body)
        self.assertEqual([b.label for b in view.children], ['找隊友', '今晚有空', '首局指南 (Beta)', '主選單', '設定 Riot ID', '這次略過'])
        self.open.assert_not_awaited()
        click = self.click(TFT)
        await next(b for b in view.children if b.label == '設定 Riot ID').callback(click)
        self.open.assert_awaited_once_with(click, 'riot')
        click.response.defer.assert_not_awaited()
        click.response.edit_message.assert_not_awaited()
        click.response.send_message.assert_not_awaited()

    async def test_skip_keeps_private_shortcuts_and_invalidates_stale_setup(self):
        self.service.change.return_value = verification.ALREADY
        body, view = await self.verify('TFT', ROLE_NAMES['hk'])
        self.assertIn('遲啲', body)
        setup, skip = view.children[-2:]
        click = self.click('TFT')
        await skip.callback(click)
        reply = click.response.edit_message.await_args.kwargs
        self.assertNotIn('Riot', reply['content'])
        self.assertIn('<id:customize>', reply['content'])
        self.assertEqual([b.label for b in reply['view'].children], ['搵隊友', '今晚有空', '首局指南 (Beta)', '主選單'])
        self.assertEqual(reply['allowed_mentions'].to_dict(), {'parse': []})
        await setup.callback(self.click('TFT'))
        self.open.assert_not_awaited()
        self.service.change.assert_awaited_once()

    async def test_no_offer_for_other_games_failed_checks_or_staff_actions(self):
        self.assertNotIn('Riot', (await self.verify('TFT Helper'))[0])
        await self.service.respond(self.click(TFT), target_id=42)
        self.service.change.side_effect = verification.CheckFailed(verification.RULES)
        self.assertEqual(await self.verify(TFT), (verification.RULES, None))
        self.has_id.assert_not_called()

    async def test_existing_id_or_storage_failure_preserves_success(self):
        self.has_id.side_effect = [True, sqlite3.OperationalError(), TimeoutError()]
        for _ in range(3):
            body, view = await self.verify('聯盟戰棋')
            self.assertIn(verification.GRANTED, body)
            self.assertNotIn('Riot', body)
            self.assertEqual([b.label for b in view.children], ['找隊友', '今晚有空', '首局指南 (Beta)', '主選單'])
        self.assertEqual(self.has_id.call_count, 3)

    async def test_owner_origin_visibility_and_role_rechecked_before_setup(self):
        _, view = await self.verify(TFT)
        for attr, value in [('user', N(id=22, bot=False)), ('guild_id', 0), ('channel_id', 0),
                            ('channel', None), ('message', N(flags=N(ephemeral=False)))]:
            for button in view.children[-2:]:
                click = self.click(TFT)
                setattr(click, attr, value)
                await button.callback(click)
                self.assertTrue(click.response.send_message.await_args.kwargs['ephemeral'])
                click.response.edit_message.assert_not_awaited()
        await next(b for b in view.children if b.label == '設定 Riot ID').callback(self.click())
        self.open.assert_not_awaited()
