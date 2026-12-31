"""Private browse shortcuts through the existing menu and fresh query entry points."""
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock, patch

import config
import discord
from cogs.squad_plans import PlanMenu
from features.plan_browse_ui import browse, tonight_end, tonight_pick
from features.plan_services import AccessError, query
from features.squad_plans import HK, PLAY_STYLES, PlanBook


class BrowseShortcuts(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.now = 10000
        self.book = PlanBook(Path(tmp.name) / 'plans.json', clock=lambda: self.now)
        self.cog = N(book=self.book, bot=N(get_cog=lambda _: None), choose_destination=AsyncMock())
        self.guild = N(id=config.GUILD_ID)
        self.source_patch = patch('features.plan_services.source', new=AsyncMock())
        self.source = self.source_patch.start()
        self.addCleanup(self.source_patch.stop)
        self.user = N(id=2, roles=[])

    def interaction(self, *, owner=2, guild=None):
        return N(user=self.user if owner == 2 else N(id=owner, roles=[]), guild=self.guild,
                 guild_id=self.guild.id if guild is None else guild, channel_id=30,
                 response=N(is_done=lambda: False, defer=AsyncMock(), send_message=AsyncMock(),
                            send_modal=AsyncMock()), edit_original_response=AsyncMock())

    def plan(self, *, game='FC', capacity=3, status='open', mode='PC', start=10100,
             play_style=None, team_context=None):
        p = self.book.create(guild=self.guild.id, channel=30, owner=100+len(self.book.all()),
                             game=game, mode=mode, start=start, party=1, capacity=capacity,
                             play_style=play_style, team_context=team_context)
        self.book.publish(p['id'], 900+len(self.book.all()))
        self.book.state['plans'][p['id']]['status'] = status
        return p['id']

    async def show(self, **kwargs):
        i = self.interaction()
        await browse(self.cog, i, **kwargs)
        return i.edit_original_response.await_args.kwargs

    @staticmethod
    def button(result, label):
        return next(b for b in result['view'].children if b.label == label)

    async def test_tonight_direct_menu_is_private_and_does_not_register(self):
        self.plan(game='Ready')
        self.plan(game='Over', status='ended')
        i = self.interaction()
        menu = PlanMenu(self.cog, 2)
        self.assertEqual([len(row['components']) for row in menu.to_components()], [3, 3])
        with patch('cogs.squad_plans.can_read', return_value=True):
            self.assertTrue(await menu.interaction_check(i))
            self.assertFalse(await menu.interaction_check(self.interaction(owner=3)))
        await menu.tonight.callback(i)
        i.response.defer.assert_awaited_once_with(ephemeral=True)
        result = i.edit_original_response.await_args.kwargs
        self.assertTrue(result['view'].tonight)
        self.assertEqual(len(result['embed'].fields), 1)
        self.assertIn('Ready', result['embed'].fields[0].name)
        self.assertTrue(all(not p['members'] for p in self.book.all()))

    async def test_tonight_lists_game_time_vacancies_before_mode_without_default_beginner_badge(self):
        key = self.plan(game='Ready', mode='PC / Ranked')
        result = await self.show(tonight=True)
        field = result['embed'].fields[0]
        self.assertTrue(field.name.startswith('Ready · '))
        self.assertTrue(field.value.startswith('<t:10100:f>'))
        self.assertLess(field.value.index('尚有 2 個名額'), field.value.index('PC / Ranked'))
        self.assertNotIn('新手友善', field.value)
        self.book.state['plans'][key]['play_style'] = 'beginner'
        field = (await self.show(tonight=True))['embed'].fields[0]
        self.assertIn('🌱 新手友善', field.value)
        self.assertFalse(self.book.get(key)['members'])

    async def test_private_tonight_mic_per_card_with_member_permissions_and_refresh(self):
        from cogs.squad_plans import SquadPlans
        from features.menu_views import QuickBarView

        self.source_patch.stop()  # Keep real source, can_read and role checks. Stub only Discord transport.
        role = N(id=config.VERIFIED_ROLE_ID, name='Member', managed=False, permissions=discord.Permissions.none())
        self.user = Mock(spec=discord.Member, id=2, bot=False, roles=[role], guild_permissions=discord.Permissions.none())
        self.cog.bot.user = N(id=9)
        perms = discord.Permissions(view_channel=True, read_message_history=True)
        channel = Mock(spec=discord.TextChannel, guild=self.guild, id=30)
        channel.permissions_for.return_value = perms
        channel.fetch_message = AsyncMock(return_value=N(author=self.cog.bot.user))
        self.guild.fetch_member = AsyncMock(return_value=self.user)
        self.guild.fetch_roles = AsyncMock(return_value=[role])
        self.guild.fetch_channel = AsyncMock(return_value=channel)
        self.cog.tonight_entry = SquadPlans.tonight_entry.__get__(self.cog)
        button = next(b for b in QuickBarView(N()).children if b.custom_id == 'bartender:quick:tonight')
        self.plan(play_style='beginner', team_context={'tags': ['text']})
        mic = self.plan(start=10200, play_style='beginner', team_context={'tags': ['mic']})
        self.book.act(mic, 887766554433, 'join')
        before = self.book.path.read_bytes(), self.book.all()
        i = self.interaction()
        i.channel = channel
        i.client = N(get_cog={'SquadPlans': self.cog}.get)
        i.response.is_done = lambda: bool(i.response.defer.await_count)
        await button.callback(i)
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        result = i.edit_original_response.await_args.kwargs

        async def press(label):
            i = self.interaction()
            await self.button(result, label).callback(i)
            i.response.defer.assert_awaited_once_with(ephemeral=True)
            return i.edit_original_response.await_args.kwargs

        for action in (None, '🌱 新手友善', '刷新'):
            if action:
                result = await press(action)
                self.assertTrue(result['view'].beginner)
            first, second = result['embed'].fields
            self.assertNotIn('可不開麥', first.value)
            self.assertIn('🌱 新手友善 · 可不開麥', second.value)
            self.assertTrue(second.value.endswith(f'[前往原卡報名](https://discord.com/channels/{self.guild.id}/30/902)'))
            self.assertNotIn('887766554433', str(result['embed'].to_dict()))
            self.assertFalse(result['allowed_mentions'].users)
        other = self.interaction(owner=3)
        await self.button(result, '刷新').callback(other)
        self.assertTrue(other.response.send_message.await_args.kwargs['ephemeral'])
        other.edit_original_response.assert_not_awaited()
        self.assertEqual(channel.fetch_message.await_count, 6)
        self.assertEqual((self.book.path.read_bytes(), self.book.all()), before)

        for permission in ('view_channel', 'read_message_history'):
            setattr(perms, permission, False)
            result = await press('刷新')
            self.assertFalse(result['embed'].fields)
            setattr(perms, permission, True)
        channel.fetch_message.side_effect = discord.NotFound(N(status=404, reason='gone'), '')
        result = await press('刷新')
        self.assertFalse(result['embed'].fields)
        channel.fetch_message.side_effect = TimeoutError()
        result = await press('刷新')
        self.assertIn('暫時無法核對', result['embed'].description)
        self.assertFalse(result['embed'].fields)
        channel.fetch_message.side_effect = None
        result = await press('刷新')
        self.assertIn('可不開麥', result['embed'].fields[1].value)

    async def test_tonight_projects_only_explicit_mic_and_leaves_other_lists_and_pick_unchanged(self):
        self.plan()
        self.plan(team_context={'tags': ['text']})
        self.plan(team_context={'tags': ['welcome']}, play_style='beginner')
        self.plan(play_style='beginner')
        mic = self.plan(team_context={'tags': ['mic'], 'server': 'HiddenServer', 'detail': 'HiddenDetail'})
        regular = await query(self.cog, self.guild, 2)
        tonight = await query(self.cog, self.guild, 2, tonight=True)
        self.assertEqual(len(tonight), 5)
        for row, normal in zip(tonight, regular):
            self.assertIs(row['mic_optional'], row['id'] == mic)
            self.assertEqual(row, dict(normal, channel=30, mic_optional=row['id'] == mic))
            self.assertNotIn('mic_optional', normal)
            self.assertNotIn('team_context', row)
        result = await self.show(tonight=True)
        values = '\n'.join(f.value for f in result['embed'].fields)
        self.assertEqual(values.count('可不開麥'), 1)
        self.assertIn('\n可不開麥\n', values)
        self.assertNotIn('Hidden', values)
        i = self.interaction()
        with patch('random.choice', side_effect=lambda choices: next(r for r in choices if r['id'] == mic)):
            await self.button(result, '🎲 隨機挑一局').callback(i)
        self.assertNotIn('可不開麥', i.edit_original_response.await_args.kwargs['embed'].description)
        self.book.state['plans'][mic]['owner'] = 2
        for mine in (True, False):
            fields = (await self.show(mine=mine))['embed'].fields
            self.assertTrue(fields)
            self.assertNotIn('可不開麥', '\n'.join(f.value for f in fields))

    async def test_tonight_refresh_uses_final_tags_and_drops_replaced_card(self):
        first = self.plan(team_context={'tags': ['mic']})
        second = self.plan(start=10200, team_context={'tags': ['text']})
        result = await self.show(tonight=True)
        self.assertIn('可不開麥', result['embed'].fields[0].value)

        async def edit_during_lookup(cog, guild, actor, plan):
            if plan['id'] == second:
                self.book.state['plans'][first]['message'] = 999
                self.book.state['plans'][second]['team_context']['tags'] = ['mic']

        self.source.side_effect = edit_during_lookup
        i = self.interaction()
        await self.button(result, '刷新').callback(i)
        fields = i.edit_original_response.await_args.kwargs['embed'].fields
        self.assertEqual(len(fields), 1)
        self.assertIn('可不開麥', fields[0].value)
        self.assertTrue(fields[0].value.endswith('/30/902)'))

    async def test_tonight_layout_preserves_checked_content_and_rechecks_on_refresh(self):
        from features.resident_package import TONIGHT_LAYOUTS
        self.plan(mode='@here **' * 300, play_style='beginner', team_context={'tags': ['mic']})
        before = self.book.path.read_bytes()
        original = await self.show(tonight=True)
        lines = original['embed'].fields[0].value.splitlines(keepends=True)
        self.assertEqual(len(lines), 5)
        parts = dict(zip(('time', 'places', 'mode', 'tags'), lines[:4]))
        self.assertIn('可不開麥', parts['tags'])
        self.assertIn('尚有 2 個名額', parts['places'])
        self.assertTrue(lines[-1].endswith('/30/901)'))
        with patch('features.resident_search.feature_mode', new_callable=AsyncMock) as select:
            for name, (_, layout) in TONIGHT_LAYOUTS.items():
                with self.subTest(name=name):
                    select.return_value = name
                    i = self.interaction()
                    await self.button(original, '刷新').callback(i)
                    i.edit_original_response.assert_awaited_once()
                    result = i.edit_original_response.await_args.kwargs
                    field = result['embed'].fields[0]
                    self.assertEqual(field.value, ''.join(parts[k] for k in layout) + lines[-1])
                    self.assertLessEqual(len(field.value), 440)
                    self.assertEqual(result['allowed_mentions'].to_dict(), {'parse': []})
                    i.response.send_message.assert_not_awaited()

            self.source.side_effect = AccessError('denied')
            i = self.interaction()
            await self.button(original, '刷新').callback(i)
            denied = i.edit_original_response.await_args.kwargs['embed']
            self.assertFalse(denied.fields)
            self.assertNotIn('/30/901', str(denied.to_dict()))
        self.assertEqual(before, self.book.path.read_bytes())

    async def test_tonight_ten_long_modes_leave_room_for_badges_status_and_complete_links(self):
        for n in range(10):
            self.plan(game='FC' * 100, mode='@here **' * 300, start=10100+n, status='gathering',
                      play_style='beginner', team_context={'tags': ['mic']})
        # Stress the reserved space with a longer label than the current translation.
        style = '新手友善' * 50
        with patch.dict(PLAY_STYLES, beginner=style):
            result = await self.show(tonight=True, game='FC' * 40, beginner=True, space=True)
        embed = result['embed']
        self.assertEqual(len(embed.fields), 10)
        self.assertLessEqual(len(embed), 6000)
        for n, field in enumerate(embed.fields):
            self.assertLessEqual(len(field.name), 120)
            self.assertLessEqual(len(field.value), 440)
            self.assertIn(f'<t:{10100+n}:f>', field.value)
            self.assertIn('尚有 2 個名額', field.value)
            self.assertIn(f'… · 集合中\n{style} · 可不開麥\n', field.value)
            self.assertTrue(field.value.endswith(f'[前往原卡報名](https://discord.com/channels/{self.guild.id}/30/{901+n})'))

    async def test_existing_menu_then_one_click_space_checks_latest_cards(self):
        available = self.plan(game='有位')
        self.plan(game='不限', capacity=None)
        full = self.plan(game='滿額', capacity=2)
        self.book.act(full, 3, 'join')
        self.plan(game='進行中房間', status='live')
        self.plan(game='結束', status='ended')
        self.plan(game='待開局', status='due')
        self.plan(game='集合中', status='gathering')
        i = self.interaction()
        await PlanMenu(self.cog, 2).discover.callback(i)
        result = i.edit_original_response.await_args.kwargs
        self.source.reset_mock()
        j = self.interaction()
        await self.button(result, '尚有空位').callback(j)
        result = j.edit_original_response.await_args.kwargs
        names = '\n'.join(f.name for f in result['embed'].fields)
        for title in ('有位', '不限', '待開局', '集合中'):
            self.assertIn(title, names)
        for title in ('滿額', '進行中房間', '結束'):
            self.assertNotIn(title, names)
        self.assertEqual(self.source.await_count, 6)
        self.assertTrue(result['view'].space)
        self.assertIn('招募人數不限', '\n'.join(f.value for f in result['embed'].fields))
        # A new signup after the last screen is reflected by the very next refresh.
        self.book.act(available, 3, 'join')
        self.book.act(available, 4, 'join')
        j = self.interaction()
        await self.button(result, '刷新').callback(j)
        self.assertNotIn('有位', '\n'.join(f.name for f in j.edit_original_response.await_args.kwargs['embed'].fields))
        self.assertEqual(self.book.get(available)['members'], [3, 4])

    async def test_full_ended_and_unknown_legacy_never_offer_signup(self):
        full = self.plan(game='滿額', capacity=2)
        self.book.act(full, 2, 'join')
        ended = self.plan(game='結束', status='ended')
        self.book.state['plans'][ended]['owner'] = 2
        self.cog.bot.user = N(id=9)
        self.cog.bot.get_cog = lambda _: N(states={55: N(guild_id=self.guild.id, leader_id=2,
            join_now=[], join_later=[], channel_id=30, message_id=55, mode='舊卡', cancelled=False)},
            is_state_expired=lambda _: False)
        with patch('features.plan_services.fresh_source', new=AsyncMock(return_value=(N(), N(fetch_message=AsyncMock(return_value=N(author=N(id=9))))))):
            result = await self.show(mine=True)
            details = '\n'.join(f.value for f in result['embed'].fields)
            self.assertIn('報名已滿額', details)
            self.assertNotIn('前往原卡報名', details)
            self.assertNotIn('尚欠', details)
            self.assertNotIn('不限', details)
            self.assertEqual(details.count('查看原卡'), 3)
            self.assertFalse((await self.show(mine=True, space=True))['embed'].fields)

    async def test_deadline_and_revoked_access_are_rechecked(self):
        key = self.plan()
        self.book.state['plans'][key]['owner'] = 2
        result = await self.show(mine=True, space=True)
        self.now = 10100 + 2*3600 + 1
        j = self.interaction()
        await self.button(result, '刷新').callback(j)
        self.assertFalse(j.edit_original_response.await_args.kwargs['embed'].fields)
        details = '\n'.join(f.value for f in (await self.show(mine=True))['embed'].fields)
        self.assertNotIn('前往原卡報名', details)
        self.assertIn('報名狀態待核對', details)
        self.now = 10000
        self.source.side_effect = AccessError('denied')
        result = await self.show(space=True)
        self.assertFalse(result['embed'].fields)

    async def test_filter_pagination_clear_and_empty_creation(self):
        for n in range(12):
            self.plan(game=f'FC {n}')
        self.plan(game='Apex')
        result = await self.show(space=True, game='FC')
        i = self.interaction()
        await self.button(result, '下一頁').callback(i)
        second = i.edit_original_response.await_args.kwargs
        self.assertEqual(len(second['embed'].fields), 2)
        self.assertEqual((second['view'].game, second['view'].space, second['view'].page), ('FC', True, 1))
        i = self.interaction()
        await self.button(second, '清除篩選').callback(i)
        reset = i.edit_original_response.await_args.kwargs
        self.assertEqual((reset['view'].game, reset['view'].space, reset['view'].page), ('', False, 0))
        result = await self.show(game='不存在', space=True)
        self.assertIn('清除篩選或發起約局', result['embed'].description)
        i = self.interaction()
        await self.button(result, '發起約局').callback(i)
        self.cog.choose_destination.assert_awaited_once_with(i)
        self.assertEqual(len(self.book.all()), 13)  # Selection opens, no plan is published.

    async def test_empty_public_browse_opens_existing_private_ideas_without_draft(self):
        from features.plan_inspiration import Ideas
        for filters in ({}, dict(game='沒有此遊戲', space=True)):
            with self.subTest(filters=filters):
                i = self.interaction()
                if filters:
                    self.plan(game='Apex')  # Real plans exist, but none match this filter.
                    await browse(self.cog, i, **filters)
                else:
                    await PlanMenu(self.cog, 2).discover.callback(i)
                result = i.edit_original_response.await_args.kwargs
                button = self.button(result, '✨ 今晚玩什麼？')
                before = self.book.all()
                click = self.interaction()
                with patch('cogs.squad_plans.can_read', return_value=True), \
                     patch('features.plan_inspiration.lobby', return_value=None):
                    await button.callback(click)
                click.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
                reply = click.edit_original_response.await_args.kwargs
                self.assertIsInstance(reply['view'], Ideas)
                self.assertIn('組隊靈感，並非正在招募', reply['embed'].footer.text)
                self.assertFalse(reply['allowed_mentions'].everyone)
                click.response.send_message.assert_not_awaited()
                click.response.send_modal.assert_not_awaited()
                self.cog.choose_destination.assert_not_awaited()
                self.assertEqual(self.book.all(), before)

    async def test_empty_ideas_localization_and_three_button_rows(self):
        for hk, label in ((False, '✨ 今晚玩什麼？'), (True, '✨ 今晚玩咩好？')):
            with self.subTest(hk=hk):
                self.user.roles = [N(name='語境偏好｜香港', managed=False, permissions=N(value=0))] if hk else []
                result = await self.show(game='沒有此遊戲', space=True)
                labels = [b.label for b in result['view'].children]
                self.assertEqual(labels.count(label), 1)
                for existing in ('發起約局', '清除篩選', '返回主選單'):
                    self.assertIn(existing, labels)
                self.assertFalse(self.button(result, '清除篩選').disabled)
                self.assertEqual([b.label for b in result['view'].children if b.row == 2],
                                 ['發起約局', label, '返回主選單'])
                components = result['view'].to_components()
                self.assertEqual(len(components), 4)
                self.assertTrue(all(len(row['components']) <= 3 for row in components))
                self.assertTrue(all(len(b.label) <= 80 for b in result['view'].children))
                self.assertLessEqual(len(result['embed']), 6000)

    async def test_ideas_shortcut_denies_wrong_owner_guild_or_lost_access(self):
        result = await self.show()
        button = self.button(result, '✨ 今晚玩什麼？')
        with patch('features.plan_inspiration.inspire', new=AsyncMock()) as inspire:
            with patch('cogs.squad_plans.can_read', return_value=True) as can_read:
                for click in (self.interaction(owner=99), self.interaction(guild=self.guild.id+1)):
                    await button.callback(click)
                    click.response.send_message.assert_awaited_once()
                    self.assertTrue(click.response.send_message.await_args.kwargs['ephemeral'])
                    click.response.defer.assert_not_awaited()
                can_read.assert_not_called()
            with patch('cogs.squad_plans.can_read', return_value=False) as can_read:
                click = self.interaction()
                await button.callback(click)
                can_read.assert_called_once_with(click)
                click.response.send_message.assert_awaited_once()
                click.response.defer.assert_not_awaited()
            inspire.assert_not_awaited()
        self.cog.choose_destination.assert_not_awaited()

    async def test_ideas_shortcut_absent_for_mine_results_and_lookup_failure(self):
        self.assertFalse((await self.show(mine=True))['view'].ideas_button)
        self.plan()
        self.assertFalse((await self.show())['view'].ideas_button)
        for error in (AccessError('temporary_failure'), OSError('offline fixture'),
                      discord.HTTPException(N(status=503, reason='down'), '')):
            with patch('features.plan_browse_ui.query', new=AsyncMock(side_effect=error)):
                result = await self.show(game='沒有此遊戲', space=True)
            self.assertIsNone(result['view'].ideas_button)
            self.assertNotIn('發起約局', [b.label for b in result['view'].children])
            self.assertIn('這不代表沒有約局', result['embed'].description)

    async def test_random_pick_requeries_current_game_and_has_no_signup_side_effect(self):
        first = self.plan(game='FC one')
        self.plan(game='FC two')
        self.plan(game='Apex')
        self.plan(game='FC live', status='live')
        result = await self.show(game='FC')
        before = self.book.all()
        self.source.reset_mock()
        i = self.interaction()
        with patch('random.choice', side_effect=lambda choices: choices[0]) as pick:
            await self.button(result, '🎲 隨機挑一局').callback(i)
        candidates = pick.call_args.args[0]
        self.assertEqual({r['game'] for r in candidates}, {'FC one', 'FC two'})
        self.assertEqual(self.source.await_count, 3)
        chosen = i.edit_original_response.await_args.kwargs
        self.assertIn('https://discord.com/channels/', chosen['embed'].description)
        self.assertIn('<t:10100:f>', chosen['embed'].description)
        self.assertIn('PC', chosen['embed'].description)
        self.assertIn('尚有 2 個名額', chosen['embed'].description)
        self.assertIn('未代你報名', chosen['embed'].footer.text)
        self.assertFalse(chosen['allowed_mentions'].everyone)
        self.assertEqual(self.book.all(), before)
        # Full cards reduce the suitable count; only show the shortcut for two or more.
        self.book.act(first, 3, 'join')
        self.book.act(first, 4, 'join')
        self.assertNotIn('🎲 隨機挑一局', [b.label for b in (await self.show(game='FC'))['view'].children])

    async def test_random_pick_excludes_owner_and_confirmed_members(self):
        self.plan(game='可加入一')
        self.plan(game='可加入二')
        own = self.plan(game='自己發起')
        self.book.state['plans'][own]['owner'] = 2
        joined = self.plan(game='已報名', capacity=5)
        self.book.act(joined, 2, 'join')
        result = await self.show()
        i = self.interaction()
        with patch('random.choice', side_effect=lambda choices: choices[0]) as pick:
            await self.button(result, '🎲 隨機挑一局').callback(i)
        self.assertEqual({r['game'] for r in pick.call_args.args[0]}, {'可加入一', '可加入二'})

    async def test_plan_styles_are_visible_in_private_browse_and_random_pick(self):
        for index, style in enumerate(PLAY_STYLES):
            plan = self.book.create(guild=self.guild.id, channel=30, owner=100+index,
                                    game='FC', mode='PC', start=10100, party=1, capacity=3, play_style=style)
            self.book.publish(plan['id'], 900+index)
        before = self.book.path.read_bytes()
        result = await self.show(space=True)
        self.assertEqual(len(result['embed'].fields), 3)
        for label in PLAY_STYLES.values():
            self.assertIn(label, '\n'.join(field.value for field in result['embed'].fields))
        i = self.interaction()
        with patch('random.choice', side_effect=lambda choices: choices[0]):
            await self.button(result, '🎲 隨機挑一局').callback(i)
        picked = i.edit_original_response.await_args.kwargs
        self.assertTrue(any(label in picked['embed'].description for label in PLAY_STYLES.values()))
        self.assertEqual(self.book.path.read_bytes(), before)
        self.assertFalse(picked['allowed_mentions'].everyone)

    async def test_rows_changed_during_query_are_not_claimed_as_available(self):
        first = self.plan(game='已變動')
        second = self.plan(game='仍可加入')
        async def authorize(cog, guild, actor, plan):
            if plan['id'] == second:
                self.book.act(first, 3, 'join')
                self.book.act(first, 4, 'join')
        self.source.side_effect = authorize
        result = await self.show(space=True)
        self.assertEqual(len(result['embed'].fields), 1)
        self.assertIn('仍可加入', result['embed'].fields[0].name)

    async def test_random_pick_rejects_wrong_actor_guild_revocation_and_failure(self):
        self.plan(game='FC one')
        self.plan(game='FC two')
        result = await self.show()
        button = self.button(result, '🎲 隨機挑一局')
        self.source.reset_mock()
        for actor in (self.interaction(owner=99), self.interaction(guild=self.guild.id+1)):
            await button.callback(actor)
            actor.response.defer.assert_not_awaited()
        self.source.assert_not_awaited()
        for reason, expected in [('denied', '目前沒有可核對'), ('temporary_failure', '暫時無法核對')]:
            self.source.side_effect = AccessError(reason)
            i = self.interaction()
            with patch('random.choice') as pick:
                await button.callback(i)
                pick.assert_not_called()
            reply = i.edit_original_response.await_args.kwargs
            self.assertIsNone(reply['embed'])
            self.assertIn(expected, reply['content'])
            self.assertNotIn('https://', reply['content'])
        self.cog.choose_destination.assert_not_awaited()

    async def test_modal_keeps_space_and_all_shortcuts_check_owner_and_guild(self):
        result = await self.show(space=True, game='FC')
        i = self.interaction()
        await self.button(result, '篩選遊戲').callback(i)
        modal = i.response.send_modal.await_args.args[0]
        modal.game._value = 'Apex'
        with patch('features.plan_browse_ui.browse', new=AsyncMock()) as render:
            await modal.on_submit(self.interaction())
            self.assertEqual(render.await_args.kwargs, dict(mine=False, game='Apex', space=True, tonight=False, beginner=False))
            for actor in (self.interaction(owner=99), self.interaction(guild=self.guild.id+1)):
                for button in result['view'].children:
                    await button.callback(actor)
                await modal.on_submit(actor)
                self.assertTrue(actor.response.send_message.await_count)
                actor.response.send_modal.assert_not_awaited()
            self.assertEqual(render.await_count, 1)
        self.cog.choose_destination.assert_not_awaited()

    async def test_legacy_fetch_outage_does_not_suggest_creating_a_duplicate(self):
        old = N(guild_id=self.guild.id, leader_id=2, join_now=[], join_later=[],
                channel_id=30, message_id=55)
        self.cog.bot.get_cog = lambda _: N(states={55: old})
        with patch('features.plan_services.fresh_source', new=AsyncMock()) as fetch:
            fetch.side_effect = AccessError('temporary_failure')
            for error in (None, TimeoutError(), discord.HTTPException(N(status=503, reason='down'), '')):
                if error:
                    fetch.side_effect = None
                    fetch.return_value = (N(), N(fetch_message=AsyncMock(side_effect=error)))
                result = await self.show(mine=True)
                self.assertIn('暫時無法核對', result['embed'].description)
                self.assertNotIn('發起約局', [b.label for b in result['view'].children])
            for error in (discord.NotFound(N(status=404, reason='gone'), ''),
                          discord.Forbidden(N(status=403, reason='hidden'), '')):
                fetch.return_value = (N(), N(fetch_message=AsyncMock(side_effect=error)))
                result = await self.show(mine=True)
                self.assertIn('目前沒有可顯示', result['embed'].description)

    async def test_query_failure_is_not_empty_success_and_does_not_offer_creation(self):
        self.plan()
        self.source.side_effect = AccessError('temporary_failure')
        result = await self.show(space=True)
        self.assertIn('這不代表沒有約局', result['embed'].description)
        self.assertNotIn('發起約局', [b.label for b in result['view'].children])
        self.assertIn('刷新', [b.label for b in result['view'].children])

    async def test_live_rooms_never_claim_available_slots(self):
        self.plan(status='live', capacity=None)
        result = await self.show()
        detail = result['embed'].fields[0].value
        self.assertIn('房間空位未核對', detail)
        self.assertNotIn('不限', detail)
        self.assertNotIn('前往原卡報名', detail)
        self.assertFalse((await self.show(space=True))['embed'].fields)

    async def test_long_content_is_bounded_and_language_and_mentions_are_safe(self):
        for _ in range(10):
            self.plan(game='@everyone **' * 100, mode='@here **' * 300)
        result = await self.show(game='@everyone')
        self.assertEqual(len(result['embed'].fields), 10)
        self.assertLessEqual(len(result['embed']), 6000)
        for f in result['embed'].fields:
            self.assertLessEqual(len(f.name), 120)
            self.assertLessEqual(len(f.value), 440)
            self.assertIn('[前往原卡報名](https://discord.com/channels/', f.value)
            self.assertTrue(f.value.endswith(')'))
            self.assertNotIn('@everyone', f.name)
            self.assertNotIn('@here', f.value)
        self.assertFalse(result['allowed_mentions'].everyone)
        self.assertEqual(result['embed'].title, '看看現有約局')
        self.user.roles = [N(name='語境偏好｜香港', managed=False, permissions=N(value=0))]
        result = await self.show(game='空白')
        self.assertEqual(result['embed'].title, '睇吓現有約局')
        self.assertIn('暫時冇', result['embed'].description)
        self.assertIn('揀遊戲篩選', [b.label for b in result['view'].children])
        self.assertTrue(all(sum(b.row == row for b in result['view'].children) <= 3 for row in range(3)))

    @staticmethod
    def hk(value):
        return datetime.fromisoformat(value).replace(tzinfo=HK).timestamp()

    def test_tonight_boundary_midnight_four_am_and_year_rollover(self):
        for now, expected in (
            ('2026-12-10T20:00:00', '2026-12-11T04:00:00'),
            ('2026-12-11T00:00:00', '2026-12-11T04:00:00'),
            ('2026-12-11T03:59:59', '2026-12-11T04:00:00'),
            ('2026-12-11T04:00:00', '2026-12-12T04:00:00'),
            ('2026-12-31T23:59:59', '2027-01-01T04:00:00'),
        ):
            with self.subTest(now=now):
                self.assertEqual(tonight_end(self.hk(now)), self.hk(expected))
                self.assertIs(type(tonight_end(self.hk(now))), int)

    async def test_tonight_single_tap_from_existing_menu_is_private_and_read_only(self):
        self.now = self.hk('2026-12-10T20:00:00')
        self.plan(game='今晚', start=self.now+3600)
        self.plan(game='凌晨最後', start=self.hk('2026-12-11T03:59:59'))
        self.plan(game='截止時間', start=self.hk('2026-12-11T04:00:00'))
        self.plan(game='明晚', start=self.now+86400)
        for title, field, value in (
            ('已開始', 'start', self.now),
            ('已過時', 'start', self.now-60),
            ('時間不明', 'start', 0),
            ('主持', 'owner', 2),
            ('已報名', 'members', [2]),
            ('等待重新確認', 'members', [2]),
            ('已滿', 'members', [3,4]),
            ('進行中', 'status', 'live'),
            ('已取消', 'status', 'cancelled'),
            ('沒有原卡', 'message', None),
        ):
            key = self.plan(game=title, start=self.now+7200)
            self.book.state['plans'][key][field] = value
            if title == '等待重新確認':
                self.book.state['plans'][key]['unconfirmed'] = [2]
        # The real source resolver rejects missing/deleted/hidden cards.
        async def authorize(cog, guild, actor, plan):
            if not plan['message']:
                raise AccessError('unknown_result')
        self.source.side_effect = authorize
        original = self.book.path.read_bytes(), self.book.all()
        i = self.interaction()
        await PlanMenu(self.cog, 2).discover.callback(i)
        view = i.edit_original_response.await_args.kwargs
        j = self.interaction()
        await self.button(view, '今晚有空').callback(j)
        result = j.edit_original_response.await_args.kwargs
        self.assertEqual([f.name for f in result['embed'].fields], ['今晚 · 即將開始', '凌晨最後 · 即將開始'])
        self.assertIn('11/12 04:00 UTC+8', result['embed'].description)
        self.assertTrue(result['view'].tonight)
        self.assertFalse(result['allowed_mentions'].everyone)
        self.assertFalse(result['allowed_mentions'].users)
        j.response.defer.assert_awaited_once_with(ephemeral=True)
        self.assertEqual((self.book.path.read_bytes(), self.book.all()), original)
        self.cog.choose_destination.assert_not_awaited()

    async def test_tonight_composes_paging_game_space_toggle_and_clear(self):
        self.now = self.hk('2026-12-10T20:00:00')
        for n in range(12):
            self.plan(game=f'FC {n}', start=self.now+3600+n)
        self.plan(game='Apex', start=self.now+3600)
        result = await self.show(tonight=True, space=True, game='FC')
        i = self.interaction()
        await self.button(result, '下一頁').callback(i)
        second = i.edit_original_response.await_args.kwargs
        self.assertEqual(len(second['embed'].fields), 2)
        self.assertEqual((second['view'].tonight, second['view'].space, second['view'].game), (True, True, 'FC'))
        i = self.interaction()
        await self.button(second, '篩選遊戲').callback(i)
        modal = i.response.send_modal.await_args.args[0]
        modal.game._value = 'Apex'
        i = self.interaction()
        await modal.on_submit(i)
        filtered = i.edit_original_response.await_args.kwargs
        self.assertTrue(filtered['view'].tonight)
        self.assertTrue(filtered['view'].space)
        self.assertEqual(len(filtered['embed'].fields), 1)
        for label, expected in (('尚有空位', (True, False)), ('今晚有空', (False, True))):
            i = self.interaction()
            await self.button(filtered, label).callback(i)
            view = i.edit_original_response.await_args.kwargs['view']
            self.assertEqual((view.tonight, view.space), expected)
            self.assertEqual(view.game, 'Apex')
        i = self.interaction()
        await self.button(filtered, '清除篩選').callback(i)
        view = i.edit_original_response.await_args.kwargs['view']
        self.assertEqual((view.tonight, view.space, view.game, view.page), (False, False, '', 0))
        self.assertTrue(self.button(i.edit_original_response.await_args.kwargs, '清除篩選').disabled)

    async def test_tonight_refresh_and_random_recheck_time_capacity_and_membership(self):
        self.now = self.hk('2026-12-10T23:00:00')
        self.plan(game='已開始', start=self.now+1800)
        full = self.plan(game='新滿員', start=self.now+7200)
        joined = self.plan(game='新報名', start=self.now+7200)
        valid = self.plan(game='仍可加入', start=self.now+7200)
        self.plan(game='下個晚上', start=self.now+86400)
        result = await self.show(tonight=True)
        self.now = self.hk('2026-12-11T00:00:00')
        self.book.act(full, 3, 'join')
        self.book.act(full, 4, 'join')
        self.book.act(joined, 2, 'join')
        before = self.book.all()
        i = self.interaction()
        with patch('random.choice', side_effect=lambda choices: choices[0]) as choose:
            await self.button(result, '🎲 隨機挑一局').callback(i)
        self.assertEqual([r['id'] for r in choose.call_args.args[0]], [valid])
        self.assertEqual(self.book.all(), before)
        self.assertIn('未代你報名', i.edit_original_response.await_args.kwargs['embed'].footer.text)
        self.assertIn('11/12 04:00 UTC+8', i.edit_original_response.await_args.kwargs['embed'].description)
        i = self.interaction()
        await self.button(result, '刷新').callback(i)
        fresh = i.edit_original_response.await_args.kwargs
        self.assertEqual([f.name for f in fresh['embed'].fields], ['仍可加入 · 即將開始'])
        self.assertIn('11/12 04:00 UTC+8', fresh['embed'].description)
        self.now = self.hk('2026-12-11T04:00:00')
        i = self.interaction()
        await self.button(fresh, '刷新').callback(i)
        fresh = i.edit_original_response.await_args.kwargs
        self.assertIn('12/12 04:00 UTC+8', fresh['embed'].description)
        self.assertEqual([f.name for f in fresh['embed'].fields], ['下個晚上 · 即將開始'])

    async def test_tonight_empty_revocation_failure_and_foreign_callbacks(self):
        self.now = self.hk('2026-12-10T20:00:00')
        self.plan(start=self.now+3600)
        self.plan(start=self.now+7200)
        result = await self.show(tonight=True)
        for actor in (self.interaction(owner=99), self.interaction(guild=self.guild.id+1)):
            await self.button(result, '今晚有空').callback(actor)
            actor.response.defer.assert_not_awaited()
            actor.response.send_message.assert_awaited_once()
        for reason, text in (('denied', '目前沒有符合'), ('temporary_failure', '這不代表沒有約局')):
            self.source.side_effect = AccessError(reason)
            i = self.interaction()
            await self.button(result, '刷新').callback(i)
            fresh = i.edit_original_response.await_args.kwargs
            self.assertFalse(fresh['embed'].fields)
            self.assertIn(text, fresh['embed'].description)
            self.assertFalse(self.button(fresh, '清除篩選').disabled)
            labels = [b.label for b in fresh['view'].children]
            self.assertEqual('發起約局' in labels, reason == 'denied')
            i = self.interaction()
            with patch('random.choice') as choose:
                await self.button(result, '🎲 隨機挑一局').callback(i)
                choose.assert_not_called()
            self.assertNotIn('https://', i.edit_original_response.await_args.kwargs['content'])

    async def test_tonight_never_applies_to_mine_and_language_stays_private(self):
        self.now = self.hk('2026-12-10T20:00:00')
        key = self.plan(start=self.now+86400)
        self.book.state['plans'][key]['owner'] = 2
        result = await self.show(mine=True, tonight=True)
        self.assertFalse(result['view'].tonight)
        self.assertEqual(len(result['embed'].fields), 1)
        self.assertNotIn('今晚有空', [b.label for b in result['view'].children])
        self.user.roles = [N(name='語境偏好｜香港', managed=False, permissions=N(value=0))]
        result = await self.show(tonight=True)
        self.assertIn('暫時冇', result['embed'].description)
        self.assertIn('11/12 04:00 UTC+8', result['embed'].description)

    async def test_tonight_reopened_book_keeps_plans_without_saving_availability(self):
        self.now = self.hk('2026-12-10T20:00:00')
        self.plan(game='仍可加入', start=self.now+3600)
        before = self.book.path.read_bytes()
        await self.show(tonight=True)
        self.cog.book = PlanBook(self.book.path, clock=lambda: self.now)
        result = await self.show(tonight=True)
        self.assertEqual([f.name for f in result['embed'].fields], ['仍可加入 · 即將開始'])
        self.assertEqual(self.book.path.read_bytes(), before)
        normal = await self.show()
        self.assertFalse(normal['view'].tonight)

    def test_tonight_invalid_times_fail_closed_before_card_lookup(self):
        for invalid in (None, '', '123', True, float('nan'), float('inf'), -1, 0):
            with self.subTest(start=invalid):
                self.assertFalse(tonight_pick(self.cog, dict(start=invalid), 2, self.now, tonight_end(self.now)))

    async def test_tonight_game_and_beginner_filters_compose_without_registration(self):
        self.now = self.hk('2026-12-10T20:00:00')
        good = self.plan(game='Apex Legends', start=self.now+600)
        other = self.plan(game='FC27', start=self.now+600)
        skilled = self.plan(game='Apex Legends', start=self.now+600)
        for key in (good, other):
            self.book.state['plans'][key]['play_style'] = 'beginner'
        self.book.state['plans'][skilled]['play_style'] = 'competitive'
        self.plan(game='Apex Legends', start=self.now+86400)
        before = self.book.all()
        result = await self.show(tonight=True)
        i = self.interaction()
        await self.button(result, '🌱 新手友善').callback(i)
        result = i.edit_original_response.await_args.kwargs
        i = self.interaction()
        await self.button(result, '篩選遊戲').callback(i)
        form = i.response.send_modal.await_args.args[0]
        form.game._value = 'Apex'
        i = self.interaction()
        await form.on_submit(i)
        result = i.edit_original_response.await_args.kwargs
        self.assertEqual([f.name for f in result['embed'].fields], ['Apex Legends · 即將開始'])
        self.assertIn('新手友善', result['embed'].description)
        self.assertTrue(result['view'].tonight)
        self.assertTrue(result['view'].beginner)
        self.assertEqual(self.book.all(), before)
        i = self.interaction()
        await self.button(result, '清除篩選').callback(i)
        self.assertFalse(i.edit_original_response.await_args.kwargs['view'].beginner)

    async def test_beginner_refresh_and_pick_recheck_style_and_visibility(self):
        for _ in range(12):
            key = self.plan()
            self.book.state['plans'][key]['play_style'] = 'beginner'
        result = await self.show(beginner=True)
        i = self.interaction()
        await self.button(result, '下一頁').callback(i)
        second = i.edit_original_response.await_args.kwargs
        self.assertTrue(second['view'].beginner)
        self.assertEqual(len(second['embed'].fields), 2)
        for plan in self.book.state['plans'].values():
            plan['play_style'] = 'competitive'
        i = self.interaction()
        with patch('random.choice') as choose:
            await self.button(result, '🎲 隨機挑一局').callback(i)
            choose.assert_not_called()
        i = self.interaction()
        await self.button(result, '刷新').callback(i)
        self.assertFalse(i.edit_original_response.await_args.kwargs['embed'].fields)
        self.source.side_effect = AccessError('temporary_failure')
        i = self.interaction()
        await self.button(result, '刷新').callback(i)
        self.assertIn('這不代表沒有約局', i.edit_original_response.await_args.kwargs['embed'].description)

    async def test_private_home_tonight_uses_real_entry_and_denies_lost_access(self):
        from cogs.squad_plans import SquadPlans
        from features.menu_views import QuickBarView

        self.cog.tonight_entry = SquadPlans.tonight_entry.__get__(self.cog)
        view = QuickBarView(N())
        button = next(b for b in view.children if b.custom_id == 'bartender:quick:tonight')
        self.now = self.hk('2026-12-10T20:00:00')
        self.plan(game='EA SPORTS FC', start=self.now+3600)
        original = self.book.path.read_bytes()
        for authorized in (False, True):
            i = self.interaction()
            i.client = N(get_cog={'SquadPlans': self.cog}.get)
            i.response.is_done = lambda: bool(i.response.defer.await_count)
            with patch('cogs.squad_plans.can_read', return_value=authorized):
                await button.callback(i)
            if not authorized:
                self.source.assert_not_awaited()
                self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        result = i.edit_original_response.await_args.kwargs
        self.assertIn('EA SPORTS FC', result['embed'].fields[0].name)
        self.assertIn('尚有 2 個名額', result['embed'].fields[0].value)
        self.assertFalse(result['allowed_mentions'].users)
        self.assertTrue(result['view'].tonight)
        self.assertEqual(self.book.path.read_bytes(), original)

    async def test_tonight_orders_only_checked_cards_and_recomputes_after_revocation(self):
        self.now = self.hk('2026-12-10T20:00:00')
        def add(game, channel, offset, *, owner=None, style=None, test=False):
            plan = self.book.create(guild=self.guild.id, channel=channel, owner=owner or channel,
                                    game=game, mode='PC', start=self.now+offset, party=1,
                                    capacity=3, play_style=style, analytics_test=test)
            self.book.publish(plan['id'], 900+len(self.book.all()))
            return plan['id']

        for day in (2, 1):
            self.now -= day*86400
            add('history', 31, 600, owner=2)
            add('other history', 32, 600, owner=5)
            add('test history', 33, 600, owner=2, test=True)
            self.now += day*86400
        add('Other', 32, 600)
        add('Casual', 33, 700)
        add('New', 34, 800, style='beginner')
        add('Regular', 31, 900)
        add('Here', 30, 1000)
        original = self.book.path.read_bytes()
        result = await self.show(tonight=True)
        def games(panel):
            return [field.name.split(' · ')[0] for field in panel['embed'].fields]
        self.assertEqual(games(result), ['Here', 'Regular', 'New', 'Other', 'Casual'])
        self.assertIn('常用', result['embed'].description)
        async def revoke(cog, guild, actor, plan):
            if plan['channel'] in (30, 31):
                raise AccessError('denied')
        self.source.side_effect = revoke
        i = self.interaction()
        await self.button(result, '刷新').callback(i)
        fresh = i.edit_original_response.await_args.kwargs
        self.assertEqual(games(fresh), ['New', 'Other', 'Casual'])
        self.assertEqual(self.book.path.read_bytes(), original)
        self.assertEqual(games(await self.show()), ['Other', 'Casual', 'New'])

    async def test_tonight_skips_irrelevant_requests_but_rechecks_when_source_changes(self):
        self.now = self.hk('2026-12-10T20:00:00')
        self.plan(game='Tomorrow', start=tonight_end(self.now))
        self.plan(game='Live', start=self.now+600, status='live')
        test_key = self.plan(game='Test', start=self.now+600)
        self.book.state['plans'][test_key]['analytics_test'] = True
        for name, attr, value in [('Mine', 'owner', 2), ('Joined', 'members', [2]),
                                  ('Full', 'party', 3), ('Missing', 'message', None)]:
            key = self.plan(game=name, start=self.now+600)
            self.book.state['plans'][key][attr] = value
        key = self.plan(game='Last slot', start=self.now+800)
        async def fill(cog, guild, actor, plan):
            self.book.state['plans'][key]['party'] = 3
        self.source.side_effect = fill
        result = await self.show(tonight=True)
        self.source.assert_awaited_once()
        self.assertEqual(self.source.await_args.args[-1]['game'], 'Last slot')
        self.assertFalse(result['embed'].fields)

    async def test_tonight_does_not_fetch_a_cancelled_later_card(self):
        self.now = self.hk('2026-12-10T20:00:00')
        active = self.plan(game='FC', start=self.now+600)
        later = self.plan(game='Apex', start=self.now+900)

        async def cancel_later(cog, guild, actor, plan):
            if plan['id'] != active:
                raise AccessError('temporary_failure')
            self.book.act(later, self.book.get(later)['owner'], 'cancel')

        self.source.side_effect = cancel_later
        result = await self.show(tonight=True)
        self.source.assert_awaited_once()
        self.assertEqual(len(result['embed'].fields), 1)
        self.assertIn('FC', result['embed'].fields[0].name)

    async def test_tonight_beginner_list_and_pick_skip_unrelated_source_outage(self):
        self.now = self.hk('2026-12-10T20:00:00')
        friendly = self.plan(game='FC', start=self.now+600)
        other = self.plan(game='Apex', start=self.now+900)
        second = self.plan(game='TFT', start=self.now+1200)
        for key in (friendly, second):
            self.book.state['plans'][key]['play_style'] = 'beginner'
        self.book.state['plans'][other]['play_style'] = 'competitive'

        async def check(cog, guild, actor, plan):
            if plan['id'] == other:
                raise AccessError('temporary_failure')

        self.source.side_effect = check
        result = await self.show(tonight=True, beginner=True)
        self.assertEqual([c.args[-1]['id'] for c in self.source.await_args_list], [friendly, second])
        self.assertEqual(len(result['embed'].fields), 2)
        self.source.reset_mock()
        i = self.interaction()
        with patch('random.choice', side_effect=lambda choices: choices[0]) as choose:
            await self.button(result, '🎲 隨機挑一局').callback(i)
        self.assertEqual([c.args[-1]['id'] for c in self.source.await_args_list], [friendly, second])
        self.assertEqual([r['id'] for r in choose.call_args.args[0]], [friendly, second])
        self.assertIn('FC', i.edit_original_response.await_args.kwargs['embed'].description)

    async def test_tonight_cutoff_during_check_requires_refresh(self):
        self.now = self.hk('2026-12-11T03:50:00')
        self.plan(start=self.now+300)
        async def cross_boundary(*args):
            self.now = tonight_end(self.now)
        self.source.side_effect = cross_boundary
        result = await self.show(tonight=True)
        self.assertFalse(result['embed'].fields)
        self.assertIn('暫時無法核對', result['embed'].description)
        self.assertNotIn('發起約局', [b.label for b in result['view'].children])
