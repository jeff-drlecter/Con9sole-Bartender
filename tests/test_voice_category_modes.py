"""Exercise voice-card entry, selectors and modal submits with synthetic Discord state."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace as N
import unittest
from unittest.mock import AsyncMock, Mock, patch

import config
import discord

from cogs.squad_cards import (CardView, Details, GamePicker, ModePicker,
                              RecruitmentChoices, game_profile, interest_topic)
from cogs.squad_plans import game_hint
from core import squad_modes


class VoiceCategoryModes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.user = N(id=7, bot=False, roles=[])
        self.channel = N(id=10, category=N(name='聯盟戰棋 TFT'), members=[self.user])
        self.session = dict(id='s1', mode='', missing=None, message=99, destination=30)
        self.tempvc = N(queue_mode_name=Mock())
        self.cog = N(state={'sessions': {'10': self.session}}, lock=asyncio.Lock(),
                     save=Mock(), render=AsyncMock(),
                     bot=N(get_channel=lambda key: self.channel,
                           get_cog=lambda name: self.tempvc if name == 'TempVC' else None))
        self.enterContext(patch('cogs.squad_cards.is_admin_or_helper', return_value=False))
        self.enterContext(patch('features.squad_notify_confirm.requires_confirmation', return_value=False))

    def interaction(self):
        return N(user=self.user, guild_id=config.GUILD_ID, channel_id=30, type=discord.InteractionType.component,
                 message=N(id=501, flags=N(ephemeral=True)),
                 response=N(send_message=AsyncMock(), send_modal=AsyncMock(), defer=AsyncMock()),
                 followup=N(send=AsyncMock()), edit_original_response=AsyncMock())

    async def open_settings(self):
        card = CardView(self.cog, '10', self.session)
        i = self.interaction()
        i.message.id, i.message.flags.ephemeral = 99, False
        await next(b for b in card.children if b.custom_id == 'squad:s1').callback(i)
        self.assertTrue(i.response.send_message.call_args.kwargs['ephemeral'])
        return i.response.send_message.call_args.kwargs['view']

    def assert_not_saved(self):
        self.cog.save.assert_not_called()
        self.cog.render.assert_not_awaited()
        self.tempvc.queue_mode_name.assert_not_called()

    async def test_all_shared_categories_offer_modes_and_both_custom_paths_hide_game(self):
        for game, presets in squad_modes.PLAN_MODES.items():
            with self.subTest(game=game):
                self.channel.category.name = f'🎮｜{game}'
                before = deepcopy(self.session)
                view = await self.open_settings()
                self.assertEqual(game_hint(self.channel), game)
                self.assertFalse(any(isinstance(c, GamePicker) for c in view.children))
                picker = next(c for c in view.children if isinstance(c, ModePicker))
                self.assertEqual([o.value for o in picker.options][1:-1], list(presets))
                for custom in ('mode', 'count'):
                    i = self.interaction()
                    if custom == 'mode':
                        picker._values = ['__custom__']
                        await picker.callback(i)
                    else:
                        await next(b for b in view.children if getattr(b, 'label', '') == '其他數量／自訂').callback(i)
                    modal = i.response.send_modal.call_args.args[0]
                    self.assertIsInstance(modal, Details)
                    self.assertEqual(list(modal.children), [modal.mode, modal.missing])
                self.assertEqual(self.session, before)
                self.assert_not_saved()

    async def test_tft_double_up_prefills_one_and_remains_editable_without_topic_change(self):
        view = await self.open_settings()
        topic = interest_topic(self.channel, self.session)
        picker = next(c for c in view.children if isinstance(c, ModePicker))
        picker._values = [squad_modes.DOUBLE_UP]
        await picker.callback(self.interaction())
        self.assertEqual(self.session['missing'], 1)
        self.assertEqual(self.session['game'], squad_modes.TFT)
        self.assertEqual(self.session['mode'], squad_modes.DOUBLE_UP)
        self.tempvc.queue_mode_name.assert_called_once_with(self.channel, squad_modes.DOUBLE_UP)
        await next(b for b in view.children if getattr(b, 'label', '') == '缺 3 人').callback(self.interaction())
        self.assertEqual(self.session['missing'], 3)
        picker._values = ['__custom__']
        i = self.interaction()
        await picker.callback(i)
        modal = i.response.send_modal.call_args.args[0]
        self.assertEqual(modal.missing.default, '3')
        modal.mode._value, modal.missing._value = '積分對戰／自訂', '5'
        modal.game._value = 'Hidden forged input'
        await modal.on_submit(self.interaction())
        self.assertEqual(self.session['missing'], 5)
        self.assertEqual(self.session['game'], squad_modes.TFT)
        self.assertEqual(self.session['mode'], '積分對戰／自訂')
        self.assertEqual(interest_topic(self.channel, self.session), topic)
        self.tempvc.queue_mode_name.assert_called_with(self.channel, '積分對戰／自訂')
        picker = next(c for c in (await self.open_settings()).children if isinstance(c, ModePicker))
        picker._values = ['積分對戰']
        await picker.callback(self.interaction())
        self.assertEqual(self.session['missing'], 5)  # Only Double Up applies the default.

    async def test_category_wins_over_old_other_or_cross_game_profile_without_read_migration(self):
        for profile in ('other', 'fc', '2k27'):
            with self.subTest(profile=profile):
                self.session.update(profile=profile, game='Old custom game')
                before = deepcopy(self.session)
                view = await self.open_settings()
                picker = next(c for c in view.children if isinstance(c, ModePicker))
                self.assertEqual(picker.profile, 'tft')
                self.assertEqual(self.session, before)
                picker._values = [squad_modes.DOUBLE_UP]
                await picker.callback(self.interaction())
                self.assertEqual(self.session['profile'], 'tft')
                self.assertEqual(self.session['game'], squad_modes.TFT)

    async def test_same_family_nba_profile_and_existing_game_remain(self):
        self.channel.category.name = 'NBA 2K'
        self.session.update(profile='2k27', game='NBA 2K27', missing=4)
        topic = interest_topic(self.channel, self.session)
        picker = next(c for c in (await self.open_settings()).children if isinstance(c, ModePicker))
        self.assertIn('Crew HQ', [o.value for o in picker.options])
        picker._values = ['Crew HQ']
        await picker.callback(self.interaction())
        self.assertEqual(self.session['game'], 'NBA 2K27')
        self.assertEqual(self.session['profile'], '2k27')
        self.assertEqual(self.session['missing'], 4)
        self.assertEqual(interest_topic(self.channel, self.session), topic)
        self.channel.category.name = 'NBA 2K27'
        self.session.pop('profile')
        self.assertEqual(game_profile(self.channel, self.session), '2k27')

    async def test_generic_picker_and_manual_details_still_work(self):
        self.channel.category.name = '朋友聚會'
        view = await self.open_settings()
        picker = next(c for c in view.children if isinstance(c, GamePicker))
        picker._values = ['other']
        i = self.interaction()
        await picker.callback(i)
        view = i.edit_original_response.call_args.kwargs['view']
        i = self.interaction()
        await view.details(i)
        modal = i.response.send_modal.call_args.args[0]
        self.assertIn(modal.game, modal.children)
        modal.game._value, modal.mode._value, modal.missing._value = '手動遊戲', '自訂玩法', ''
        await modal.on_submit(self.interaction())
        self.assertEqual(self.session['game'], '手動遊戲')
        self.assertEqual(self.session['mode'], '自訂玩法')
        self.assertIsNone(self.session['missing'])

    async def test_stale_mode_and_details_reject_category_profile_game_changes(self):
        for surface in ('preset', 'custom', 'modal'):
            for change in ('category', 'profile', 'game'):
                with self.subTest(surface=surface, change=change):
                    self.setUp()
                    picker = next(c for c in (await self.open_settings()).children if isinstance(c, ModePicker))
                    modal = Details(self.cog, '10', self.session)
                    modal.mode._value, modal.missing._value = 'stale mode', '2'
                    if change == 'category':
                        self.channel.category.name = 'Apex Legends'
                    else:
                        self.session[change] = 'other'
                    before = deepcopy(self.session)
                    i = self.interaction()
                    if surface == 'modal':
                        await modal.on_submit(i)
                    else:
                        picker._values = ['__custom__' if surface == 'custom' else squad_modes.DOUBLE_UP]
                        await picker.callback(i)
                    self.assertEqual(self.session, before)
                    self.assert_not_saved()
                    i.response.send_modal.assert_not_awaited()

    async def test_generic_game_picker_cannot_override_newly_recognized_category(self):
        self.channel.category.name = '朋友聚會'
        picker = next(c for c in (await self.open_settings()).children if isinstance(c, GamePicker))
        picker._values = ['fc']
        self.channel.category.name = '聯盟戰棋 TFT'
        await picker.callback(self.interaction())
        self.assert_not_saved()

    async def test_ended_replaced_or_departed_sessions_cannot_edit_any_surface(self):
        for change in ('ended', 'replaced', 'departed'):
            for surface in ('entry', 'count', 'details', 'modal', 'mode'):
                with self.subTest(change=change, surface=surface):
                    self.setUp()
                    card = CardView(self.cog, '10', self.session)
                    view = RecruitmentChoices(self.cog, '10', self.session)
                    modal = Details(self.cog, '10', self.session)
                    modal.mode._value, modal.missing._value = 'bad', '1'
                    if change == 'ended':
                        self.session['ended'] = 123
                    elif change == 'replaced':
                        self.cog.state['sessions']['10'] = dict(self.session)
                    else:
                        self.channel.members = []
                    i = self.interaction()
                    if surface == 'entry':
                        await card.edit(i)
                    elif surface == 'count':
                        await view.set_count(i, 2)
                    elif surface == 'details':
                        await view.details(i)
                    elif surface == 'modal':
                        await modal.on_submit(i)
                    else:
                        picker = next(c for c in view.children if isinstance(c, ModePicker))
                        picker._values = [squad_modes.DOUBLE_UP]
                        await picker.callback(i)
                    i.response.send_modal.assert_not_awaited()
                    self.assert_not_saved()

    async def test_decorated_category_topics_stay_stable_after_presets_and_details(self):
        from features import squad_interest
        import config
        for category in ('⚔️｜Monster Hunter', '🔫｜Apex Legends', '🪖｜Battlefield 6'):
            for surface in ('mode', 'details'):
                with self.subTest(category=category, surface=surface):
                    self.setUp()
                    self.channel.category.name = category
                    historical = squad_interest.topic(config.GUILD_ID, category)
                    self.assertEqual(interest_topic(self.channel, self.session), historical)
                    view = await self.open_settings()
                    if surface == 'mode':
                        picker = next(c for c in view.children if isinstance(c, ModePicker))
                        picker._values = [picker.options[1].value]
                        await picker.callback(self.interaction())
                    else:
                        i = self.interaction()
                        await view.details(i)
                        modal = i.response.send_modal.call_args.args[0]
                        modal.mode._value, modal.missing._value = '自訂玩法', '2'
                        await modal.on_submit(self.interaction())
                    self.assertEqual(interest_topic(self.channel, self.session), historical)
                    self.assertEqual(self.session['interest_topic'], historical)
                    # Persisted session after restart / room deletion retains the same scope.
                    self.assertEqual(interest_topic(None, deepcopy(self.session)), historical)

    async def test_existing_topic_receipts_and_ended_footprint_data_are_not_rewritten(self):
        old_topic = {'id': 'legacy-topic', 'label': 'Old game · custom', 'guild_id': 1}
        self.session.update(ended=123, profile='other', game='Old custom', interest_topic=old_topic)
        before = deepcopy(self.session)
        self.assertIs(interest_topic(self.channel, self.session), old_topic)
        RecruitmentChoices(self.cog, '10', self.session)
        self.assertEqual(self.session, before)
        self.assert_not_saved()
