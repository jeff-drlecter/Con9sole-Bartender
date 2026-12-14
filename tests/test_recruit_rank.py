"""Real Discord views, synthetic players and temporary stores. Never use a live bot."""
import unittest
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import discord
import test_plan_community as plans
import test_squad_room_community as rooms
from core.squad_modes import TFT, DOUBLE_UP
from features.plan_browse_ui import InstantDraft
from features.plan_delivery_ui import Draft
from features.recruit_rank import RECENT, declaration, describe, ladder, member_lines, remember
# Bind the real destination resolver before the draft fixture patches fresh_source.
from features.squad_interest_card_form import InterestDraft
from features.squad_plans import PlanBook
from features import voice_rank


def select(form, tier='翡翠'):
    form.tier._values = [tier]
    form.division._values = ['II']
    form.season._value = '19'


class Ranks(unittest.TestCase):
    def test_no_guess_or_cross_ladder(self):
        self.assertEqual(ladder(TFT, 'TW／積分對戰'), 'solo')
        self.assertEqual(ladder(TFT, DOUBLE_UP), 'duo')
        self.assertEqual(ladder('Apex Legends', '積分聯賽'), 'apex')
        self.assertEqual(ladder('Delta Force', '全面戰場'), 'war')
        self.assertEqual(ladder('Delta Force', '烽火地帶'), 'ops')
        for game, mode in ((TFT, '一般對戰／練習陣容'), (TFT,'雙人搭檔／積分對戰'), ('GTA', '積分聯賽')):
            self.assertIsNone(ladder(game, mode))
        for args in [('solo', '大師', 'I'), ('apex', '翡翠'), ('solo', '@everyone'),
                     ('solo', '銀牌', 'V'), ('solo', '金牌', '', 'x1')]:
            with self.assertRaises(ValueError):
                declaration(*args)

    def test_season_refresh_out_of_order_and_expiry(self):
        state, voice = {}, {}
        bot = N(get_cog=lambda name: N(book=N(state=state)) if name == 'SquadPlans' else N(state=voice))
        remember(state, 1, 3, declaration('solo', '翡翠', season='19', now=100))
        remember(voice, 1, 3, declaration('duo', '銀牌', now=104))
        remember(voice, 1, 3, declaration('solo', '尚未定級', season='20', now=105))
        remember(voice, 1, 3, declaration('solo', '菁英', now=101))
        self.assertEqual(member_lines(bot, 1, 4), [])
        self.assertEqual(member_lines(bot, 2, 3), [])
        rows = member_lines(bot, 1, 3, now=106)
        self.assertEqual(len(rows), 2)
        self.assertIn('S20 · 尚未定級', rows[0])
        self.assertIn('銀牌', rows[1])
        self.assertEqual(member_lines(bot, 1, 3, now=105+RECENT), [])
        self.assertEqual(describe({'tier':'@everyone'}, 'duo'), '')


class DraftTests(unittest.IsolatedAsyncioTestCase):
    click = plans.PlanCommunityTests.click

    def setUp(self):
        plans.PlanCommunityTests.setUp(self)
        self.modules['SquadPlans'] = self.cog
        self.channel.name = 'tft-吹水組隊'
        self.channel.category.name = TFT
        self.data.update(game=TFT, mode=DOUBLE_UP)

    async def form(self, view):
        i = self.click()
        i.response.send_modal = AsyncMock()
        button = next(b for b in view.children if getattr(b, 'label', '') == '我的排位（選填）')
        await button.callback(i)
        modal = i.response.send_modal.await_args.args[0]
        self.assertEqual(len(modal.to_components()), 3)
        select(modal)
        return modal

    async def test_uncertain_preview_and_concurrent_skip_fail_closed(self):
        for draft in (InstantDraft(self.cog,self.channel,42,dict(game=TFT,mode=DOUBLE_UP,party=1,missing=1),self.member),
                      Draft(self.cog,self.channel,self.member,self.data)):
            await (await self.form(draft)).on_submit(self.click())
            modal = await self.form(draft)
            select(modal, 'skip')
            i = self.click()
            async def racing():
                await draft.publish.callback(self.click())
            i.response.defer.side_effect = racing
            i.edit_original_response.side_effect = TimeoutError
            await modal.on_submit(i)
            self.assertTrue(draft.used)
            await draft.publish.callback(self.click())
            self.channel.send.assert_not_awaited()
            self.assertNotIn('recruit_ranks', self.book.state)

    async def test_conversion_must_reconfirm_after_a_change_during_authorization(self):
        draft = InterestDraft(self.cog, dict(id='a', owner=42, channel=200, revision=1), self.member,
                              dict(self.data))
        async def changed(*args, **kwargs):
            draft.recruit_rank = declaration('duo', '銀牌')
            return {'id':'a'}, self.member, None, None
        with patch('features.squad_interest_card_form.authorize', side_effect=changed), \
             patch('features.squad_interest_card_form.reply', new_callable=AsyncMock) as reply, \
             patch.object(self.book,'reserve_interest_plan') as reserve:
            await draft.confirm.callback(self.click())
            self.assertIn('重新確認', reply.await_args.args[1])
            reserve.assert_not_called()

    async def test_two_drafts_post_snapshot_only_after_confirm(self):
        for draft in (InstantDraft(self.cog,self.channel,42,dict(game=TFT,mode=DOUBLE_UP,party=1,missing=1),self.member),
                      Draft(self.cog,self.channel,self.member,self.data)):
            self.assertNotIn('翡翠', draft.summary())
            self.assertLessEqual(len(draft.to_components()), 5)
            before = self.book.path.read_bytes() if self.book.path.exists() else None
            modal = await self.form(draft)
            await modal.on_submit(self.click(88))
            self.assertNotIn('翡翠', draft.summary())
            await modal.on_submit(self.click())
            self.assertIn('S19 · 翡翠 II', draft.summary())
            self.assertEqual(before, self.book.path.read_bytes() if self.book.path.exists() else None)
            await draft.publish.callback(self.click())
            self.assertIn('S19 · 翡翠 II', self.channel.send.await_args.kwargs['embed'].description)
            self.assertEqual(self.channel.send.await_args.kwargs['allowed_mentions'].to_dict(), {'parse':[]})
            self.cog.book = self.book = PlanBook(self.book.path)
            self.assertIn('翡翠 II', member_lines(self.cog.bot,self.guild.id,42)[0])
            self.assertTrue(all(p['members'] == [] for p in self.book.all()))
        self.assertEqual(self.channel.send.await_count,2)

    async def test_cancel_late_form_and_failed_post_no_member_update(self):
        draft = Draft(self.cog,self.channel,self.member,self.data)
        modal = await self.form(draft)
        i = self.click()
        i.response.edit_message = AsyncMock()
        await draft.cancel.callback(i)
        await modal.on_submit(self.click())
        self.assertIsNone(draft.recruit_rank)
        draft = Draft(self.cog,self.channel,self.member,self.data)
        await (await self.form(draft)).on_submit(self.click())
        self.channel.send.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            await draft.publish.callback(self.click())
        self.assertNotIn('recruit_ranks', self.book.state)
        self.assertNotIn('recruit_rank', self.book.all()[0])


class VoiceTests(rooms._RecruitmentFixture):

    async def asyncSetUp(self):
        # Reuse the real original-owner and destination permission fixture.
        await super().asyncSetUp()
        self.destination.permissions_for.return_value.send_messages = True
        self.verified = self.enterContext(patch('cogs.squad_plans.is_verified_member', return_value=True))
        self.channel.category = N(name=TFT)
        self.session.update(game=TFT,mode=DOUBLE_UP)
        voice_rank.capture(self.channel, self.session)
        self.msg = self.destination.fetch_message.return_value
        self.msg.embeds = [discord.Embed(title='招募中')]
        self.msg.edit = AsyncMock()

    async def form(self):
        view = rooms.RecruitmentChoices(self.squad,'42',self.session,actor=self.member)
        b = next(b for b in view.children if getattr(b, 'label', '') == '我的排位（選填）')
        i = self.interaction()
        i.response.send_modal = AsyncMock()
        await b.callback(i)
        form = i.response.send_modal.await_args.args[0]
        select(form)
        return form

    async def test_revoked_role_or_sending(self):
        form = await self.form()
        self.verified.return_value = False
        await form.on_submit(self.interaction())
        self.verified.return_value = True
        self.destination.permissions_for.return_value.send_messages = False
        await form.on_submit(self.interaction())
        self.msg.edit.assert_not_awaited()
        self.assertNotIn('recruit_ranks', self.squad.state)

    async def test_original_only_no_dispatch(self):
        await (await self.form()).on_submit(self.interaction())
        self.msg.edit.assert_awaited_once()
        self.assertEqual(set(self.msg.edit.await_args.kwargs),{'embed','allowed_mentions'})
        self.assertIn('翡翠',self.msg.edit.await_args.kwargs['embed'].fields[0].value)
        self.assertEqual(self.squad.state['recruit_ranks']['1/5/duo']['tier'],'翡翠')
        self.squad.notify_interested.assert_not_awaited()
        self.squad.render.assert_not_awaited()

    async def test_transfer_mode_change_or_ambiguous_edit(self):
        form = await self.form()
        with patch('features.tempvc_storage.creator_id',return_value=77):
            await form.on_submit(self.interaction())
        self.session['mode']='積分對戰'
        await form.on_submit(self.interaction())
        self.msg.edit.assert_not_awaited()
        self.msg.edit.side_effect=TimeoutError
        await (await self.form()).on_submit(self.interaction())
        self.msg.edit.assert_awaited_once()
        self.assertNotIn('recruit_ranks',self.squad.state)
