"""Replay the real private plan entry, form components and confirmation against synthetic Discord."""
import unittest
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import discord
import test_plan_community as plans
from cogs.squad_plans import card, open_creation
from core.squad_modes import DOUBLE_UP, TFT
from features.language_preferences import ROLE_NAMES
from features.plan_delivery_ui import Draft, PlayStyle
from features.plan_services import AccessError
from features.squad_plans import PlanBook, context_line


class DraftContext(unittest.IsolatedAsyncioTestCase):
    setUp = plans.PlanCommunityTests.setUp

    def click(self, uid=42):
        i = plans.PlanCommunityTests.click(self, uid)
        i.response.send_modal = AsyncMock()
        i.response.edit_message = AsyncMock()
        return i

    async def press(self, view, name):
        button = next(b for b in view.children if getattr(b, 'label', None) == name)
        i = self.click()
        self.assertTrue(await view.interaction_check(i))
        await button.callback(i)
        return i

    async def enter(self, game, mode, *, instant=False):
        self.channel.category.name = game
        first = self.click()
        await open_creation(first, self.cog, self.channel, instant=instant)
        self.assertTrue(first.response.send_message.await_args.kwargs['ephemeral'])
        choice = await self.press(first.response.send_message.await_args.kwargs['view'], mode)
        if instant and mode != DOUBLE_UP:
            picked = await self.press(choice.response.send_message.await_args.kwargs['view'], '欠 1 人')
            self.assertTrue(picked.response.send_message.await_args.kwargs['ephemeral'])
            return picked.response.send_message.await_args.kwargs['view']
        form = choice.response.send_modal.await_args.args[0]
        if not instant:
            form.start._value = '明天 21:00'
        submitted = self.click()
        await form.on_submit(submitted)
        submitted.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        return submitted.edit_original_response.await_args.kwargs['view']

    async def form(self, draft, label='組隊偏好（選填）'):
        self.assertLessEqual(len(draft.to_components()), 5)
        self.assertTrue(all(len(row['components']) <= 5 for row in draft.to_components()))
        i = await self.press(draft, label)
        return i.response.send_modal.await_args.args[0]

    async def submit(self, modal, i=None, **fields):
        i = i or self.click()
        # Submit only controls actually emitted by discord.py, including explicit empty values.
        values = {getattr(modal, key).custom_id: value for key, value in fields.items()}
        rows = modal.to_components()
        self.assertLessEqual(len(rows), 5)
        for row in rows:
            item = row['component']
            self.assertFalse(item['required'])
            select = item['type'] == discord.ComponentType.select.value
            item['values' if select else 'value'] = values.pop(item['custom_id'], [] if select else '')
        self.assertFalse(values)
        modal._refresh(i, rows, {})
        await modal.on_submit(i)
        return i

    async def test_open_create_preview_confirm_and_restart_both_entry_points(self):
        for game, mode, instant, detail, expected in (
                ('EA SPORTS FC', 'Clubs 球會', False, 'CM／ST', '招募位置：CM／ST'),
                ('Monster Hunter', '任務求援', True, '上位 HR 30', '任務進度：上位 HR 30')):
            draft = await self.enter(game, mode, instant=instant)
            before = self.book.all()
            self.assertNotIn('組隊偏好', draft.summary())
            edited = await self.submit(await self.form(draft), voice=['either'], tags=['text', 'mic', 'welcome'],
                                       server='跨平台', detail=detail)
            preview = edited.edit_original_response.await_args.kwargs
            self.assertEqual(preview['allowed_mentions'].to_dict(), {'parse': []})
            self.assertIn('不影響報名', preview['content'])
            self.assertIn('<#200>', preview['content'])
            self.assertLess(len(preview['content']), 2000)
            self.assertEqual(self.book.all(), before)
            self.channel.send.assert_not_awaited()
            await draft.publish.callback(self.click())
            await draft.publish.callback(self.click())
            self.channel.send.assert_awaited_once()
            posted = self.channel.send.await_args.kwargs
            self.assertEqual(posted['allowed_mentions'].to_dict(), {'parse': []})
            saved = next(p for p in PlanBook(self.book.path).all() if p['game'] == game)
            self.assertEqual(saved['members'], [])
            self.assertEqual(saved['reminders'], [])
            line = context_line(saved)
            for phrase in ('廣東話／國語皆可', '文字亦可', '歡迎首次參加', '可不開麥', '跨平台', expected):
                self.assertIn(phrase, line)
            self.assertIn(line, preview['content'])
            for embed in (posted['embed'], card(saved)):
                self.assertEqual([f.value for f in embed.fields if f.name == '組隊偏好'], [line])
            self.assertIn(77, self.book.act(saved['id'], 77, 'join')['members'])
            self.channel.send.reset_mock()

    async def test_tft_duo_unchanged_rank_and_no_role_inference(self):
        self.member.roles = [N(name=ROLE_NAMES['hk'], managed=False, permissions=discord.Permissions.none())]
        draft = await self.enter(TFT, DOUBLE_UP, instant=True)
        self.assertIn('尚欠 1 人', draft.summary())
        modal = await self.form(draft)
        self.assertIsNone(modal.detail)
        self.assertIn('唔顯示', modal.to_components()[0]['description'])
        self.assertFalse(any(o.default for o in modal.voice.options))
        await self.submit(modal, voice=['mandarin'], server='TW', tags=['ranked'])
        self.assertIn('國語（普通話）', draft.summary())
        self.assertNotIn('廣東話', draft.summary())
        rank = await self.form(draft, '我的排位（選填）')
        rank.tier._values = ['翡翠']
        await rank.on_submit(self.click())
        await draft.publish.callback(self.click())
        saved, = self.book.all()
        self.assertEqual(saved['capacity'], 2)
        self.assertEqual(saved['recruit_rank']['ladder'], 'duo')
        self.assertEqual(saved['team_context']['voice'], 'mandarin')
        self.assertNotIn('唔影響', str(card(saved).to_dict()))

    async def test_tw_and_conflicting_roles_only_change_private_instructions(self):
        for roles, words in ((['tw'], '確認揪團'), (['tw', 'hk'], '確認發起')):
            self.member.roles = [N(name=ROLE_NAMES[key], managed=False, permissions=discord.Permissions.none())
                                 for key in roles]
            draft = Draft(self.cog, self.channel, self.member, self.data)
            modal = await self.form(draft)
            self.assertIn(words, modal.to_components()[0]['description'])
            self.assertFalse(any(o.default for o in modal.voice.options))
            self.assertFalse(any(o.default for o in modal.tags.options))
            self.assertNotIn('組隊偏好', draft.summary())

    def test_reload_after_older_writer_changes_game_or_mode(self):
        import json
        from features.recruit_rank import declaration
        def publish(owner, game, mode, context=None, rank=None):
            p = self.book.create(guild=1, channel=2, owner=owner, game=game, mode=mode,
                party=1, capacity=2, start=self.now + 3600, team_context=context)
            self.book.publish(p['id'], 100 + owner, recruit_rank=rank)
            return p['id']

        first = publish(1, 'EA SPORTS FC', 'Clubs', {'detail': 'GK'})
        second = publish(2, 'EA SPORTS FC', 'Clubs', {'detail': 'GK'})
        rank = declaration('duo', '金牌')
        third = publish(3, TFT, DOUBLE_UP, {'tags': ['text']}, rank)
        same = publish(4, TFT, DOUBLE_UP, rank=rank)
        raw = json.loads(self.book.path.read_text())
        raw['plans'][first]['game'] = 'Apex Legends'
        raw['plans'][second]['game'] = 'Monster Hunter'
        raw['plans'][third]['mode'] = 'PC／' + DOUBLE_UP
        self.book.path.write_text(json.dumps(raw))
        after = PlanBook(self.book.path)
        self.assertEqual(len(after.all()), 4)
        for key in (first, second, third):
            self.assertFalse({'team_context', 'recruit_rank', 'recruit_scope'} & after.get(key).keys())
            self.assertEqual(after.get(key)['status'], 'open')
        self.assertEqual(after.get(same)['recruit_rank'], rank)
        self.assertEqual(after.state['recruit_ranks']['1/3/duo'], rank)

    async def test_edit_instant_draft_keeps_preferences_for_same_mode_only(self):
        draft = await self.enter('EA SPORTS FC', 'Clubs 球會', instant=True)
        await self.submit(await self.form(draft), voice=['cantonese'], detail='GK')
        for mode, kept in (('Clubs 球會', True), ('合作賽季', False)):
            edited = await self.press(draft, '修改')
            modal = edited.response.send_modal.await_args.args[0]
            modal.mode._value = mode
            modal.missing._value = '3'
            i = self.click()
            await modal.on_submit(i)
            draft = i.response.send_message.await_args.kwargs['view']
            self.assertEqual('招募位置：GK' in draft.summary(), kept)
        self.assertFalse(self.book.all())

    async def test_clear_and_conflicting_style_both_directions(self):
        draft = Draft(self.cog, self.channel, self.member, self.data)
        picker = next(b for b in draft.children if isinstance(b, PlayStyle))
        await self.submit(await self.form(draft), tags=['ranked'])
        picker._values = ['casual']
        await picker.callback(self.click())
        self.assertIsNone(draft.data.get('play_style'))
        self.assertIn('專注上分', draft.summary())
        clear = await self.form(draft)
        self.assertEqual([o.value for o in clear.tags.options if o.default], ['ranked'])
        await self.submit(clear)
        await picker.callback(self.click())
        self.assertEqual(draft.data['play_style'], 'casual')
        rejected = await self.submit(await self.form(draft), tags=['ranked'])
        self.assertTrue(rejected.response.send_message.await_args.kwargs['ephemeral'])
        self.assertNotIn('組隊偏好', draft.summary())
        await draft.publish.callback(self.click())
        self.assertNotIn('team_context', self.book.all()[0])

    async def test_stale_cancel_wrong_owner_or_revoked_cannot_apply(self):
        draft = Draft(self.cog, self.channel, self.member, self.data)
        stale = await self.form(draft)
        await self.submit(await self.form(draft), tags=['text'])
        for modal, click in ((stale, self.click()), (await self.form(draft), self.click(88))):
            await self.submit(modal, click, tags=['ranked'])
            click.edit_original_response.assert_not_awaited()
        self.assertEqual(draft.team_context, {'tags': ['text']})
        last = await self.form(draft)
        await draft.cancel.callback(self.click())
        await self.submit(last, tags=['ranked'])
        draft = Draft(self.cog, self.channel, self.member, self.data)
        with patch('features.plan_services.fresh_source', side_effect=AccessError('denied')):
            await self.submit(await self.form(draft), tags=['text'])
        self.assertTrue(draft.used)
        await draft.publish.callback(self.click())
        self.channel.send.assert_not_awaited()
        self.assertFalse(self.book.all())

    async def test_shared_lock_blocks_racing_rank_and_publish_on_uncertain_preview(self):
        draft = await self.enter(TFT, DOUBLE_UP)
        rank = await self.form(draft, '我的排位（選填）')
        rank.tier._values = ['翡翠']

        async def race(**kwargs):
            await rank.on_submit(self.click())
            await draft.publish.callback(self.click())
            raise TimeoutError

        i = self.click()
        i.edit_original_response.side_effect = race
        await self.submit(await self.form(draft), i, voice=['cantonese'])
        self.assertTrue(draft.used)
        self.assertIsNone(draft.recruit_rank)
        self.assertFalse(self.book.all())
        self.channel.send.assert_not_awaited()

    def test_bad_labels_fail_before_write_and_game_change_drops_old_details(self):
        for value in ({'voice': '@everyone'}, {'tags': ['not-a-tag']}, {'server': '<@123456789>'},
                      {'detail': 'A\nB'}, {'server': 'a' * 19}, {'other': 'x'}):
            with self.assertRaises(ValueError):
                self.book.create(owner=42, guild=self.guild.id, channel=200, team_context=value, **self.data)
        self.assertFalse(self.book.all())
        p = self.book.create(owner=42, guild=self.guild.id, channel=200, team_context={'detail': 'CB'}, **self.data)
        self.book.publish(p['id'], 222)
        changed = self.book.act(p['id'], 42, 'edit', changes=dict(self.data, game='Monster Hunter'))
        self.assertNotIn('team_context', changed)
