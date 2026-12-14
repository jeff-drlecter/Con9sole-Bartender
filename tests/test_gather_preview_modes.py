"""Private game-specific intent previews, before any card is published."""
import asyncio
import unittest
from types import SimpleNamespace as N
from unittest.mock import patch

import discord

import config
from core.private_source import Source
from core.squad_modes import PLAN_MODES
from features import club_gather
from features.plan_services import AccessError
from features.squad_plans import tonight_end
from features.welcome_board import GamePicker
from quick_bar_fakes import interaction


class GatherPreviewModes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(config, 'WELCOME_CHANNEL_ID', 100))
        self.now = 1_800_000_000
        self.cog = N(book=N(clock=lambda: self.now, interests=lambda: [], all=lambda: []))
        self.source = Source(10, config.GUILD_ID, 100)
        self.game = 'EA SPORTS FC'
        self.route = self.enterContext(patch.object(club_gather, 'destination',
            return_value=(None, N(id=112), self.game)))
        self.publish = self.enterContext(patch.object(club_gather, 'open_interest'))

    def click(self, *, uid=10, message=500, private=True, lang=None):
        i = interaction()
        i.type = discord.InteractionType.component
        i.guild.id = i.guild_id = config.GUILD_ID
        i.user.id = uid
        i.message.flags = discord.MessageFlags(ephemeral=private)
        i.message.id = message
        if lang:
            i.user.roles = [N(name='語境偏好｜' + lang, managed=False, permissions=discord.Permissions.none())]
        return i

    def result(self, i):
        i.message.edit.assert_not_awaited()
        i.channel.send.assert_not_awaited()
        i.followup.send.assert_not_awaited()
        payload = i.edit_original_response.await_args.kwargs
        self.assertEqual(payload['allowed_mentions'].to_dict(), {'parse': []})
        return payload

    async def choose_game(self, lang=None):
        i = self.click(lang=lang)
        picker = GamePicker(self.cog, self.source, {112: self.game}, i, N(rank=lambda _: 0))
        picker.pick._values = ['112']
        await picker.pick.callback(i)
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.addCleanup(picker.stop)
        self.publish.assert_not_awaited()
        return self.result(i)['view']

    async def test_welcome_game_then_mode_rechecks_preview_and_only_confirm_can_send(self):
        view = await self.choose_game('香港')
        self.assertIn('揀玩法', view.pick.placeholder)
        self.assertEqual([o.value for o in view.pick.options[1:]], list(PLAN_MODES[self.game]))
        self.assertTrue(view.pick.options[0].default)
        i = self.click(lang='台灣')
        view.pick._values = ['Clubs Rush']
        await view.pick.callback(i)
        i.response.defer.assert_awaited_once_with(ephemeral=True)
        self.assertEqual(self.route.await_count, 4)
        payload = self.result(i)
        next_view = payload['view']
        self.assertIn('選擇玩法', next_view.pick.placeholder)
        self.assertIn('Clubs Rush', payload['content'])
        self.assertIn('<#112>', payload['content'])
        self.assertEqual([o.value for o in next_view.pick.options if o.default], ['Clubs Rush'])
        self.assertNotEqual(view.confirm.custom_id, next_view.confirm.custom_id)
        await view.confirm.callback(self.click())
        self.publish.assert_not_awaited()
        await asyncio.gather(*(next_view.confirm.callback(self.click()) for _ in range(2)))
        self.publish.assert_awaited_once()
        self.assertEqual(self.publish.await_args.kwargs, dict(prompt_id=tonight_end(self.now),
            expires=view.expires, expected_game=self.game, board_target=112, mode='Clubs Rush'))

    async def test_chat_prefill_and_clear_preserve_original_receipt_and_cutoff(self):
        i = self.click(private=False)
        source = N(owner=10, guild=config.GUILD_ID, channel=100, prompt_id=867, expires=self.now+25)
        self.route.return_value = (None, i.channel, self.game)
        await i.response.defer(ephemeral=True, thinking=True)
        await club_gather.preview(self.cog, i, source, selected=self.game, mode='UT Rush')
        i.response.defer.assert_awaited_once()
        view = self.result(i)['view']
        self.assertEqual([o.value for o in view.pick.options if o.default], ['UT Rush'])
        self.now += 10
        j = self.click()
        view.pick._values = [view.pick.options[0].value]
        await view.pick.callback(j)
        payload = self.result(j)
        self.assertNotIn('UT Rush', payload['content'])
        self.publish.assert_not_awaited()
        await payload['view'].confirm.callback(self.click())
        self.assertEqual(self.publish.await_args.kwargs, dict(prompt_id=867, expires=source.expires,
            expected_game=self.game, board_target=None))

    async def test_invalid_selection_and_wrong_clicks_cannot_change_or_confirm_preview(self):
        view = await self.choose_game()
        for values in ([], [None], ['REC'], ['Clubs Rush', 'UT Rush'], ['@everyone']):
            i = self.click()
            view.pick._values = values
            await view.pick.callback(i)
            self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])
            i.edit_original_response.assert_not_awaited()
        view.pick._values = ['Clubs Rush']
        for callback in (view.pick.callback, view.confirm.callback):
            for i in (self.click(uid=11), self.click(message=501), self.click(private=False)):
                await callback(i)
                self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])
                i.edit_original_response.assert_not_awaited()
        self.now = view.expires
        await view.pick.callback(self.click())
        await view.confirm.callback(self.click())
        self.assertEqual(self.route.await_count, 2)
        self.publish.assert_not_awaited()

    async def test_changed_access_or_existing_card_blocks_replacement_preview(self):
        for denied in (True, False):
            view = await self.choose_game()
            i = self.click()
            view.pick._values = ['UT Rush']
            with patch.object(club_gather, 'current_cards', return_value=([], [
                    dict(guild=config.GUILD_ID, channel=112, game=self.game, message=404,
                         members=[], expires=tonight_end(self.now))])) as cards:
                if denied:
                    self.route.side_effect = AccessError('denied')
                await view.pick.callback(i)
                self.route.side_effect = None
                payload = self.result(i)
                self.assertIsNone(payload['view'])
                if denied:
                    cards.assert_not_called()
                else:
                    self.assertIn('404', payload['embed'].fields[0].value)
                await view.confirm.callback(self.click())
                self.publish.assert_not_awaited()

    async def test_unknown_game_has_no_picker_and_invalid_prefill_never_gets_confirmation(self):
        i = self.click()
        await club_gather.preview(self.cog, i, self.source, mode='REC')
        self.assertIsNone(self.result(i)['view'])
        i = self.click()
        self.route.return_value = (None, i.channel, '測試遊戲')
        await club_gather.preview(self.cog, i, self.source)
        view = self.result(i)['view']
        self.assertEqual(view.children, [view.confirm])
        await view.confirm.callback(self.click())
        self.assertNotIn('mode', self.publish.await_args.kwargs)
