"""Enter via the shared menu. All actors, threads and clocks are synthetic."""
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace as N
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import config
from cogs.menu import Menu
from core.private_source import Source
from features import club_hub, club_showcase, club_squad_store as store, tonight_matching
from features.club_weekly_recap import render_week
from features.first_72h import in_first_72h
from features.language_preferences import ROLE_NAMES
from features.menu_views import QuickBarView
from features.squad_plans import HK, PlanBook, tonight_end
from private_ui_fakes import attach
from quick_bar_fakes import interaction, member


class ClubTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for module in (store, tonight_matching):
            self.enterContext(patch.object(module, 'STATS_DB', path / 'stats.db'))
        self.guild = N(id=config.GUILD_ID)
        self.people = {k: member(k, guild=self.guild) for k in (10, 11)}
        for k, person in self.people.items():
            person.pending = False
            person.display_name = f'Member{k}'
            person.roles = [N(id=config.VERIFIED_ROLE_ID, name='Verified', managed=True)]
        self.bot = MagicMock()
        self.plans = N(bot=self.bot, book=PlanBook(path / 'book.json'))
        self.bot.get_cog.side_effect = {'SquadPlans': self.plans}.get
        self.i = self.click()
        self.source = Source(10, self.guild.id, 100)

    def click(self, uid=10):
        i = interaction(self.people[uid], guild=self.guild)
        i.guild_id = self.guild.id = config.GUILD_ID
        i.client = self.bot
        i.type = discord.InteractionType.component
        i.message.flags = discord.MessageFlags(ephemeral=True)
        i.channel.category = N(name='⚽｜EA SPORTS FC')
        i.channel.permissions_for.return_value = discord.Permissions.all()
        return attach(i, self.people)

    async def hub(self):
        menu = QuickBarView(N(club_hub_entry=Menu.club_hub_entry.__get__(self), record_usage=AsyncMock()))
        i = self.i
        i.message.flags = discord.MessageFlags(ephemeral=False)
        await next(b for b in menu.children if b.label == '我的俱樂部').callback(i)
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        i.message.edit.assert_not_awaited()
        result = i.edit_original_response.await_args.kwargs
        self.assertEqual(result['allowed_mentions'].to_dict(), {'parse': []})
        self.assertIn('EA SPORTS FC', result['content'])
        return result['view']

    async def test_menu_first_live_return_and_consent(self):
        view = await self.hub()
        self.assertFalse(await view.interaction_check(self.i))
        self.assertFalse(await view.interaction_check(self.click(11)))
        i = self.click()
        await view.starter.callback(i)
        live = i.edit_original_response.await_args.kwargs['view']
        self.assertTrue(live.beginner)
        back = self.click()
        await live.back.callback(back)
        self.assertIsInstance(back.edit_original_response.await_args.kwargs['view'], club_hub.Hub)
        guided = self.click()
        await view.guided.callback(guided)
        result = guided.edit_original_response.await_args.kwargs
        self.assertIn('新手同行 · EA SPORTS FC', result['content'])
        until = tonight_end(self.plans.book.clock())
        self.assertFalse(tonight_matching.snapshot(self.source, until)['enabled'])
        await next(b for b in result['view'].children if b.label == '同意並登記').callback(self.click())
        self.assertEqual(tonight_matching.snapshot(self.source, until)['label'], '新手同行 · EA SPORTS FC')
        self.assertFalse(self.plans.book.all())

    def test_newcomer_window_uses_elapsed_time(self):
        now = datetime(2026, 12, 8, 19, tzinfo=timezone.utc)
        for age, expected in [(-1, False), (0, True), (72 * 3600 - 1, True), (72 * 3600, False)]:
            joined = (now - timedelta(seconds=age)).astimezone(HK)
            self.assertEqual(in_first_72h(joined, now=now), expected)
        for unknown in (None, now.replace(tzinfo=None), now.isoformat()):
            self.assertFalse(in_first_72h(unknown, now=now))

    async def test_private_newcomer_steps_use_current_channel_and_open_read_only_board(self):
        self.i.user.joined_at = datetime.now(timezone.utc) - timedelta(hours=71)
        view = await self.hub()
        body = self.i.edit_original_response.await_args.kwargs['content']
        self.assertIn('首 72 小時', body)
        self.assertLess(body.index('按「首局指南 (Beta)」'), body.index('只報名'))
        self.assertLess(body.index('只報名'), body.index('今晚有空'))
        self.assertIn('「全部風格」查看其他約局', body)
        self.assertIn('「今晚有空」查看同好配對，同意後才會登記', body)
        self.assertIn('先揪人，時間再夾', body)
        self.assertEqual(view.starter.label, '首局指南 (Beta)')
        self.assertLessEqual(len(view.starter.label), 80)
        self.assertEqual(view.starter.style, discord.ButtonStyle.primary)
        self.assertFalse(await view.interaction_check(self.click(11)))
        click = self.click()
        await view.starter.callback(click)
        click.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.assertTrue(click.edit_original_response.await_args.kwargs['view'].beginner)
        self.assertFalse(self.plans.book.all())
        self.assertFalse(tonight_matching.snapshot(self.source, tonight_end(self.plans.book.clock()))['enabled'])
        click.followup.send.assert_not_awaited()

    async def test_newcomer_without_game_and_returning_member_keep_private_routes(self):
        self.i.user.roles.append(N(name=ROLE_NAMES['hk'], id=7, managed=False, permissions=discord.Permissions.none()))
        now = datetime.now(timezone.utc)
        for joined in (now, None, now + timedelta(hours=1), now - timedelta(days=4)):
            i = self.click()
            i.channel.category = None
            i.user.joined_at = joined
            await club_hub.open_hub(i)
            result = i.edit_original_response.await_args.kwargs
            self.assertIn('<id:customize>', result['content'])
            self.assertNotIn(result['view'].guided, result['view'].children)
            self.assertIn(result['view'].starter, result['view'].children)
            if joined == now:
                self.assertIn('撳「首局指南 (Beta)」', result['content'])
                self.assertIn('同意先會登記', result['content'])
                self.assertIn('遊戲組隊頻道確認', result['content'])
            else:
                self.assertNotIn('首 72 小時', result['content'])
                self.assertEqual(result['view'].live.style, discord.ButtonStyle.primary)

    async def test_denied_pending_member_and_revoked_role(self):
        for pending in (True, False):
            i = self.click()
            i.user.pending = pending
            if not pending:
                i.user.roles = []
            await club_hub.open_hub(i)
            self.assertNotIn('view', i.edit_original_response.await_args.kwargs)
            i.followup.send.assert_not_awaited()

    async def test_fixed_code_join_refresh_leave_and_replay(self):
        view = await self.hub()
        i = self.click()
        await view.squad.callback(i)
        lobby = i.edit_original_response.await_args.kwargs['view']
        self.assertFalse(store.seat(self.source).code)
        await lobby.create.callback(self.click())
        row = store.seat(self.source)
        self.assertTrue(row.code)
        second = self.click(11)
        await club_hub.open_hub(second)
        their = second.edit_original_response.await_args.kwargs['view']
        choose = self.click(11)
        await their.squad.callback(choose)
        enter = self.click(11)
        await choose.edit_original_response.await_args.kwargs['view'].join.callback(enter)
        modal = enter.response.send_modal.await_args.args[0]
        modal.code._value = row.code
        submit = self.click(11)
        submit.type = discord.InteractionType.modal_submit
        await modal.on_submit(submit)
        result = submit.edit_original_response.await_args.kwargs
        self.assertIn('Member10', result['content'])
        self.assertEqual(store.seat(self.source).peers, (11,))
        self.people[10].roles = []
        reload = self.click(11)
        await result['view'].refresh.callback(reload)
        self.assertNotIn('Member10', reload.edit_original_response.await_args.kwargs['content'])
        await result['view'].leave.callback(self.click(11))
        await modal.on_submit(self.click(11))
        self.assertFalse(store.seat(self.source).peers)
        self.assertFalse(self.plans.book.all())

    async def test_last_source_overwrite_excludes_peer(self):
        team = store.seat(self.source, action='create', expected='')
        store.seat(Source(11, config.GUILD_ID, 100), action='join', expected='', code=team.code)
        view = await self.hub()
        i = self.click()
        last = MagicMock(spec=discord.TextChannel)
        last.id, last.guild = 100, self.guild
        last.permissions_for.side_effect = lambda m: (discord.Permissions.all() if m.id == 10 else discord.Permissions.none())
        self.guild.fetch_channel.side_effect = [i.channel, last]
        await view.squad.callback(i)
        result = i.edit_original_response.await_args.kwargs
        self.assertIn(team.code, result['content'])
        self.assertNotIn('Member11', result['content'])

    async def test_last_member_role_revocation_blocks_forum_link(self):
        i = self.click()
        forum = MagicMock(spec=discord.ForumChannel)
        forum.guild, forum.id = self.guild, config.PLAYTEST_FORUM_ID
        def permissions(person):
            return discord.Permissions.all() if any(r.id == 111 for r in person.roles) else discord.Permissions.none()
        forum.permissions_for.side_effect = permissions
        user = self.people[10]
        user.roles.append(N(id=111, name='Game', managed=True))
        calls = []
        async def fetch_member(uid):
            if forum.id in calls:
                user.roles = user.roles[:1]
            return user

        self.guild.fetch_member.side_effect = fetch_member
        async def fetch(cid):
            calls.append(cid)
            return forum if cid == forum.id else i.channel
        self.guild.fetch_channel.side_effect = fetch
        await club_showcase.open_playtest(i)
        self.assertIn(forum.id, calls)
        self.assertNotIn(str(forum.id), i.edit_original_response.await_args.kwargs['content'])

    async def test_bound_capacity_and_expiry(self):
        row = store.seat(self.source, action='create', expected='')
        def join(k, channel=100):
            try:
                return store.seat(Source(k, config.GUILD_ID, channel), action='join',
                                  expected='', code=row.code).code
            except ValueError:
                return None
        self.assertIsNone(join(11, 101))
        result = await asyncio.gather(*(asyncio.to_thread(join, uid) for uid in range(11, 26)))
        self.assertEqual(result.count(row.code), store.CAP-1)
        with patch.object(store.time, 'time', return_value=row.expiry):
            store.prune()
            self.assertEqual(store.seat(self.source), store.Seat())
            self.assertIsNone(join(11))

    async def test_monthly_draft_routes_to_playtest_without_age_gated_content(self):
        view = await self.hub()
        i = self.click()
        await view.events.callback(i)
        events = i.response.send_message.await_args.kwargs
        self.assertTrue(events['ephemeral'])
        click = self.click()
        forum = MagicMock(spec=discord.ForumChannel)
        forum.guild, forum.id = self.guild, config.PLAYTEST_FORUM_ID
        forum.permissions_for.return_value = discord.Permissions.all()
        self.guild.fetch_channel.side_effect = {100:click.channel, forum.id:forum}.__getitem__
        await events['view'].children[-1].callback(click)
        self.assertIn(f'<#{forum.id}>', click.edit_original_response.await_args.kwargs['content'])
        forum.permissions_for.return_value = discord.Permissions.none()
        await club_showcase.open_playtest(click)
        self.assertNotIn(str(forum.id), click.edit_original_response.await_args.kwargs['content'])
        self.assertFalse(self.plans.book.all())

    async def test_highlights_hide_private_archived_nsfw_and_unreadable(self):
        i = self.click()
        parent = MagicMock(spec=discord.ForumChannel)
        parent.id, parent.guild = min(config.GAME_GUIDE_FORUM_IDS), self.guild
        parent.permissions_for.return_value = discord.Permissions.all()
        parent.is_nsfw.return_value = False
        t = MagicMock(spec=discord.Thread)
        t.guild, t.id, t.parent_id, t.parent = self.guild, 999, parent.id, parent
        t.name, t.applied_tags, t.type = '精華 @everyone', [], discord.ChannelType.public_thread
        t.archived, t.created_at = False, datetime.now(HK)
        t.is_private.return_value = False
        t.permissions_for.return_value = discord.Permissions.all()
        self.guild.active_threads = AsyncMock(return_value=[t])
        self.guild.fetch_channel.side_effect = {100:i.channel, parent.id:parent, t.id:t}.__getitem__
        await club_showcase.open_highlights(i)
        body = i.edit_original_response.await_args.kwargs['content']
        self.assertIn('<#999>', body)
        self.assertNotIn('@everyone', body)
        for field, value in [('archived', True), ('type', discord.ChannelType.private_thread),
                             ('created_at', datetime(2020, 1, 1, tzinfo=HK))]:
            with patch.object(t, field, value):
                self.assertNotIn('<#999>', await club_showcase._highlights(i, []))
        parent.is_nsfw.return_value = True
        self.assertNotIn('<#999>', await club_showcase._highlights(i, []))
        parent.is_nsfw.return_value = False
        parent.permissions_for.return_value = discord.Permissions.none()
        self.assertNotIn('<#999>', await club_showcase._highlights(i, []))

    def test_recap_badge_requires_two_visible_days_and_distinct_sessions(self):
        data = dict(start=0, end=604800, since=0, rows=[('a', 1, 1, 2), ('a', 90000, 1, 2)])
        self.assertNotIn('一週再聚', render_week(data, {1, 2}))
        data['rows'].append(('b', 99000, 1, 3))
        self.assertNotIn('一週再聚', render_week(data, {1, 2}))
        self.assertIn('一週再聚', render_week(data, {1, 2, 3}))
