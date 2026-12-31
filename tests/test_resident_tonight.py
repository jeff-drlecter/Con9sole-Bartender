"""Resident ordering is a presentation choice on the private Tonight list only."""
import tempfile
from pathlib import Path
from types import SimpleNamespace as N
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import config
from cogs.squad_plans import SquadPlans
from features.plan_browse_ui import browse
from features.plan_services import AccessError
from features.squad_plans import PlanBook


class ResidentTonight(IsolatedAsyncioTestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.book = PlanBook(Path(root) / 'plans.json', clock=lambda: 10000)
        self.guild = N(id=config.GUILD_ID)
        self.cog = N(book=self.book, bot=N(get_cog=lambda _: None))
        self.mode = self.enterContext(patch('features.resident_search.feature_mode',
                                            new=AsyncMock(return_value='soonest')))
        self.source = self.enterContext(patch('features.plan_services.source', new=AsyncMock()))

    def plan(self, game, channel, start, capacity=3):
        n = len(self.book.all())
        p = self.book.create(guild=self.guild.id, channel=channel, owner=100+n, game=game,
                             mode='PC', start=start, party=1, capacity=capacity)
        self.book.publish(p['id'], 900+n)
        return p['id']

    def interaction(self):
        response = N(defer=AsyncMock(), send_message=AsyncMock())
        response.is_done = lambda: bool(response.defer.await_count)
        return N(user=N(id=2, roles=[]), guild=self.guild, guild_id=self.guild.id,
                 channel_id=30, response=response, edit_original_response=AsyncMock())

    @staticmethod
    def games(embed):
        return [field.name.split(' · ')[0] for field in embed.fields]

    async def test_standard_then_soonest_on_refresh_changes_only_order_and_copy(self):
        self.plan('Here', 30, 10400)
        tied = {self.plan(name, 31, 10200): name for name in ('A', 'B')}
        before = self.book.path.read_bytes()
        self.mode.return_value = 'standard'
        i = self.interaction()
        with patch('cogs.squad_plans.can_read', return_value=True):
            await SquadPlans.tonight_entry(self.cog, i)
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.mode.assert_awaited_once_with(i, 'tonight')
        result = i.edit_original_response.await_args.kwargs
        standard = result['embed']
        names = [tied[key] for key in sorted(tied)]
        self.assertEqual(self.games(standard), ['Here', *names])
        self.assertIn('常用', standard.description)
        self.mode.return_value = 'soonest'
        refresh = next(b for b in result['view'].children if b.label == '刷新')
        for hk, explanation in ((False, '按開局時間由早到晚排列'), (True, '最早開局嘅排先')):
            j = self.interaction()
            if hk:
                j.user.roles = [N(name='語境偏好｜香港', managed=False, permissions=N(value=0))]
            await refresh.callback(j)
            self.mode.assert_awaited_with(j, 'tonight')
            fresh = j.edit_original_response.await_args.kwargs
            self.assertEqual(self.games(fresh['embed']), [*names, 'Here'])
            self.assertIn(explanation, fresh['embed'].description)
            self.assertNotIn('常用', fresh['embed'].description)
            self.assertCountEqual(fresh['embed'].to_dict()['fields'], standard.to_dict()['fields'])
            self.assertEqual(fresh['allowed_mentions'].to_dict(), {'parse': []})
            j.response.send_message.assert_not_awaited()

        async def revoked(cog, guild, actor, plan):
            if plan['channel'] == 31:
                raise AccessError('denied')

        self.source.side_effect = revoked
        j = self.interaction()
        await refresh.callback(j)
        remaining = j.edit_original_response.await_args.kwargs['embed']
        self.assertEqual(self.games(remaining), ['Here'])
        self.assertNotIn('/31/', str(remaining.to_dict()))
        self.assertEqual(self.book.path.read_bytes(), before)

    async def test_defer_then_mode_then_fresh_access_and_eligibility_before_paging(self):
        self.plan('Hidden', 33, 10030)
        self.book.act(self.plan('Full', 32, 10040, capacity=2), 4, 'join')
        self.book.act(self.plan('Joined', 31, 10050), 2, 'join')
        self.plan('Tomorrow', 30, 96400)
        for n in range(11):
            self.plan(f'Game{n}', 30 if n == 10 else 31, 10100+n)
        i = self.interaction()
        before = self.book.path.read_bytes()

        async def choose(interaction, key):
            interaction.response.defer.assert_awaited_once_with(ephemeral=True)
            self.source.assert_not_awaited()
            return 'soonest'

        async def source(cog, guild, actor, plan):
            if plan['channel'] == 33:
                raise AccessError('denied')

        self.mode.side_effect = choose
        self.source.side_effect = source
        await browse(self.cog, i, tonight=True)
        self.mode.assert_awaited_once_with(i, 'tonight')
        embed = i.edit_original_response.await_args.kwargs['embed']
        self.assertEqual(self.games(embed), [f'Game{n}' for n in range(10)])
        self.assertIn('1/2', embed.footer.text)
        self.assertNotIn('/33/', str(embed.to_dict()))
        self.assertEqual(self.book.path.read_bytes(), before)

    async def test_page_size_refresh_and_rollback_reset_old_controls_after_rechecking(self):
        for n in range(11):
            self.plan(f'Game{n}', 30 + n, 10100 + n)
        before = self.book.path.read_bytes()

        async def action(view=None, label='下一頁'):
            i = self.interaction()
            if view is None:
                await browse(self.cog, i, tonight=True)
            else:
                await next(b for b in view.children if b.label == label).callback(i)
            i.edit_original_response.assert_awaited_once()
            i.response.send_message.assert_not_awaited()
            result = i.edit_original_response.await_args.kwargs
            self.assertEqual(result['allowed_mentions'].to_dict(), {'parse': []})
            return result['view'], result['embed']

        old, first = await action()
        self.assertEqual(len(first.fields), 10)
        self.mode.return_value = 'soonest:5'
        view, short = await action(old)
        self.assertIn('第一頁', short.description)
        self.assertTrue(short.footer.text.startswith('1/3'))
        wrong = self.interaction()
        wrong.user.id += 1
        await view.children[2].callback(wrong)
        wrong.edit_original_response.assert_not_awaited()
        self.assertTrue(wrong.response.send_message.await_args.kwargs['ephemeral'])
        second, middle = await action(view)
        last, tail = await action(second)
        self.assertEqual(self.games(short) + self.games(middle) + self.games(tail),
                         [f'Game{n}' for n in range(11)])
        self.assertTrue(last.children[2].disabled)
        self.assertTrue(tail.footer.text.startswith('3/3'))
        self.mode.return_value = 'soonest:places,time,mode,tags:5'
        _, layout = await action(second, '刷新')
        self.assertEqual(self.games(layout), self.games(middle))
        self.assertTrue(all(f.value.startswith('尚有') for f in layout.fields))

        async def revoke(cog, guild, actor, plan):
            if plan['channel'] == 30:
                raise AccessError('denied')

        self.source.side_effect = revoke
        self.mode.return_value = 'soonest'
        restored, page = await action(last, '上一頁')
        self.assertEqual(self.games(page), [f'Game{n}' for n in range(1, 11)])
        self.assertNotIn('/30/', str(page.to_dict()))
        self.assertTrue(restored.children[2].disabled)
        self.assertTrue(page.footer.text.startswith('1/1'))
        self.assertEqual(self.book.path.read_bytes(), before)

    async def test_other_lists_random_and_denied_entry_do_not_request_order(self):
        self.plan('First', 31, 10100)
        self.plan('Next', 30, 10200)
        before = self.book.path.read_bytes()
        i = self.interaction()
        await browse(self.cog, i, tonight=True)
        view = i.edit_original_response.await_args.kwargs['view']
        self.mode.reset_mock()
        self.source.reset_mock()
        denied = self.interaction()
        with patch('cogs.squad_plans.can_read', return_value=False):
            await SquadPlans.tonight_entry(self.cog, denied)
        self.source.assert_not_awaited()
        denied.edit_original_response.assert_not_awaited()
        await browse(self.cog, self.interaction(), mine=True, tonight=True)
        await browse(self.cog, self.interaction())
        await view.pick(self.interaction())
        self.mode.assert_not_awaited()
        self.assertEqual(self.book.path.read_bytes(), before)
