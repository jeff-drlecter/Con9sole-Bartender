"""Use the original Discord buttons with synthetic members, no real transport."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as N
import unittest
from unittest.mock import AsyncMock, patch
from weakref import WeakSet

import discord

import config
from cogs.squad_plans import PlanView, card, update_room_panels
from features.plan_positions import FC, TTL
from features.plan_positions_ui import STALE, authorize
from features.squad_game_chat import SPORTS
from features.squad_plans import PlanBook, deadline


class PositionsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 1800000000
        root = Path(self.enterContext(TemporaryDirectory()))
        self.book = PlanBook(root / 'plans.json', clock=lambda: self.now)
        self.cog = N(book=self.book, bot=N(user=N(id=99)), room_panels=WeakSet(), lock=asyncio.Lock())
        self.state = discord.Client(intents=discord.Intents.none())._connection
        gid = config.GUILD_ID
        self.guild = discord.Guild(state=self.state, data={
            'id': str(gid), 'name': 'test', 'owner_id': '999',
            'roles': [dict(id=str(gid), name='@everyone', permissions='0'),
                      dict(id=str(config.VERIFIED_ROLE_ID), name='Verified', permissions=str(
                          discord.Permissions(view_channel=True, read_message_history=True, send_messages=True).value))]})
        self.guild._add_channel(discord.CategoryChannel(state=self.state, guild=self.guild, data=dict(
            id=str(SPORTS[FC][0]), name='EA SPORTS FC', type=4, position=0)))
        self.channel = discord.TextChannel(state=self.state, guild=self.guild, data=dict(
            id=str(FC), name='fc-吹水組隊💬', type=0, position=0, parent_id=SPORTS[FC][0]))
        self.guild._add_channel(self.channel)
        self.original = N(author=self.cog.bot.user, id=88, channel=self.channel, webhook_id=None)
        self.fetch = self.mock(discord.TextChannel, 'fetch_message', return_value=self.original)
        self.fresh = self.mock(discord.Guild, 'fetch_member', side_effect=self.member)
        self.roles = self.mock(discord.Guild, 'fetch_roles', return_value=self.guild.roles)
        self.route = self.mock(discord.Guild, 'fetch_channel', return_value=self.channel)
        self.key = self.create()
        for uid in range(2, 6):
            self.book.act(self.key, uid, 'late' if uid == 5 else 'join')
        self.serial = 100

    def mock(self, cls, attr, **kw):
        return self.enterContext(patch.object(cls, attr, AsyncMock(**kw)))

    def create(self, message=88, **kw):
        data = dict(guild=config.GUILD_ID, channel=FC, owner=1, game='EA SPORTS FC',
                    mode='Clubs 球會', party=2, capacity=15, start=self.now + 3600)
        key = self.book.create(**(data | kw))['id']
        self.book.publish(key, message)
        return key

    def member(self, uid, verified=True):
        return discord.Member(state=self.state, guild=self.guild, data=dict(
            user=dict(id=str(uid), username='Player', discriminator='0', avatar=None),
            roles=[str(config.VERIFIED_ROLE_ID)] if verified else [], flags=0))

    def click(self, uid, message=88, private=False):
        msg = N(id=message, flags=discord.MessageFlags(ephemeral=private))
        i = N(user=self.member(uid), guild=self.guild, guild_id=self.guild.id, channel=self.channel,
              channel_id=FC, type=discord.InteractionType.component, message=msg, data={},
              response=N(defer=AsyncMock(), send_message=AsyncMock(), is_done=lambda: False),
              followup=N(send=AsyncMock()), edit_original_response=AsyncMock())
        self.serial += 1
        i.edit_original_response.return_value = N(id=self.serial, flags=discord.MessageFlags(ephemeral=True))
        return i

    async def manage(self, uid, *, key=None, message=88):
        i = self.click(uid, message)
        public = PlanView(self.cog, self.book.get(key or self.key))
        await next(b for b in public.children if b.label.startswith('名單')).callback(i)
        return i

    async def panel(self, uid, **kw):
        i = await self.manage(uid, **kw)
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        calls = i.followup.send.await_args_list
        self.assertTrue(all(c.kwargs['ephemeral'] for c in calls))
        self.assertEqual(len(calls), 0 if uid == 1 else 1)
        reply = i.edit_original_response.await_args.kwargs
        return reply['view'], reply['content']

    async def act(self, view, value=None, *, control=None, uid=None, message=None, private=True):
        panel = view.positions
        i = self.click(uid or panel.actor, message or panel.message_id, private)
        item = control or panel.controls[int(value is None)]
        i.data = {'custom_id': item.custom_id}
        if value is not None:
            i.data['values'] = [value]
        if await view.interaction_check(i):
            await item.callback(i)
        return i

    async def choose(self, view, value=None):
        i = await self.act(view, value)
        i.response.defer.assert_awaited_once_with()
        i.edit_original_response.assert_awaited_once()
        i.followup.send.assert_not_awaited()
        result = i.edit_original_response.await_args.kwargs
        self.assertEqual(result['allowed_mentions'].to_dict(), {'parse': []})
        self.assertIs(result['view'], view)
        return result['content']

    def scheduled(self, **options):
        self.guild._add_member(self.member(5))
        self.book.act(self.key, 1, 'cancel')
        self.key = self.create(assembly_host=False, **options)
        self.book.act(self.key, 5, 'late', generation=1)
        self.cog.refresh = AsyncMock(return_value=True)

    async def punctual(self):
        i = await self.manage(5)
        reply = i.edit_original_response.await_args.kwargs
        view = reply['view']
        button = next(b for b in view.children if getattr(b, 'label', None) == '改為準時')
        return view, button, i.edit_original_response.return_value.id

    async def press_time(self, view, button, message, actor=5, private=True):
        click = self.click(actor, message, private)
        click.data = {'custom_id': button.custom_id}
        if await view.interaction_check(click):
            await button.callback(click)
        return click

    async def test_on_time_full_clubs_keeps_goalkeeper_and_both_reminders(self):
        for due in (False, True):
            for start in (False, True):
                with self.subTest(due=due, start=start):
                    self.scheduled(capacity=3, delivery_options=dict(
                        minimum=3, auto_event=False, host_notices=True))
                    self.book.act(self.key, 5, 'remind_on' if start else 'remind_off')
                    panel = await self.punctual()
                    view, button, message = panel
                    self.assertIn('稍後到　GK × 1', await self.choose(view, 'GK'))
                    # Due consent may change while this panel is open, without a new revision.
                    self.book.act(self.key, 5, 'join_due' if due else 'join_only', generation=1)
                    before = self.book.get(self.key)
                    with patch('features.plan_delivery.record_join') as notify:
                        click = await self.press_time(*panel)
                        notify.assert_not_called()
                    after = self.book.get(self.key)
                    self.assertEqual(after, dict(before, late=[], dirty=True, revision=before['revision'] + 1))
                    self.assertEqual(5 in after['assembly']['members'], due)
                    self.assertEqual(5 in after['reminders'], start)
                    self.cog.refresh.assert_awaited_once_with(after)
                    reply = click.edit_original_response.await_args.kwargs
                    self.assertIn('已改為準時', reply['content'])
                    self.assertIn('準時意向　GK × 1', reply['content'])
                    self.assertIn('稍後到　無', reply['content'])
                    self.assertIn('已確認', reply['embeds'][1].author.name)
                    self.assertNotIn(button, view.children)
                    self.assertEqual(reply['allowed_mentions'].to_dict(), {'parse': []})
                    self.assertIn('GK × 1', await self.choose(view))
                    self.assertNotIn('改為準時', [b.label for b in PlanView(self.cog, after).children])
                    with self.assertRaises(ValueError):
                        self.book.act(self.key, 6, 'join_only', generation=1)
                    self.assertEqual(PlanBook(self.book.path, clock=lambda: self.now).get(self.key), after)

    async def test_on_time_rechecks_private_binding_source_and_permissions(self):
        self.scheduled()
        view, button, message = await self.punctual()
        before = self.book.path.read_bytes()
        for args in ((message, 2), (message, 999), (message, 5, False), (message + 1, 5)):
            await self.press_time(view, button, *args)
        for field, value in [('id', 111), ('webhook_id', 11), ('author', N(id=11)),
                             ('channel', N(id=22))]:
            with patch.object(self.original, field, value):
                await self.press_time(view, button, message)
        self.fresh.side_effect = lambda uid: self.member(uid, verified=False)
        await self.press_time(view, button, message)
        self.fresh.side_effect = self.member
        with patch.object(discord.TextChannel, 'permissions_for', return_value=discord.Permissions(
                view_channel=True, read_message_history=True, send_messages=False)):
            await self.press_time(view, button, message)
        self.cog.refresh.assert_not_awaited()
        self.assertEqual(self.book.path.read_bytes(), before)

    async def test_on_time_rejects_stale_or_racing_clicks(self):
        self.scheduled()
        old = await self.punctual()
        self.book.act(self.key, 5, 'leave')
        await self.press_time(*old)
        self.assertEqual(self.book.get(self.key)['members'], [])
        self.book.act(self.key, 5, 'late')
        await self.press_time(*old)
        self.cog.refresh.assert_not_awaited()
        first, second = await self.punctual(), await self.punctual()
        await asyncio.gather(self.press_time(*first), self.press_time(*second))
        await self.press_time(*first)
        self.cog.refresh.assert_awaited_once()
        self.assertEqual(self.book.get(self.key)['late'], [])

    async def test_on_time_cutoff_during_source_lookup(self):
        self.scheduled()
        panel = await self.punctual()
        def cross_start(mid):
            self.now = self.book.get(self.key)['start']
            return self.original
        self.fetch.side_effect = cross_start
        await self.press_time(*panel)
        self.assertEqual(self.book.get(self.key)['late'], [5])
        self.cog.refresh.assert_not_awaited()

    async def test_on_time_early_click_during_pagination_is_acknowledged_privately(self):
        self.scheduled()
        for uid in range(6, 12):
            self.book.act(self.key, uid, 'join')
        opening = self.click(5)
        pages = N(flags=discord.MessageFlags(ephemeral=True), edit=AsyncMock())
        before = self.book.path.read_bytes()

        async def send(*args, **kwargs):
            if 'embeds' in kwargs:
                view = opening.edit_original_response.await_args.kwargs['view']
                msg = opening.edit_original_response.return_value.id
                early = await self.press_time(view, view.on_time, msg)
                early.response.send_message.assert_awaited_once()
                reply = early.response.send_message.await_args
                self.assertTrue(reply.kwargs['ephemeral'])
                self.assertIn('名單', reply.args[0])
                self.assertEqual(self.book.path.read_bytes(), before)
                self.cog.refresh.assert_not_awaited()
                return pages

        opening.followup.send.side_effect = send
        await PlanView(self.cog, self.book.get(self.key)).handle(opening, 'manage')
        view = opening.edit_original_response.await_args.kwargs['view']
        await self.press_time(view, view.on_time, opening.edit_original_response.return_value.id)
        self.assertEqual(self.book.get(self.key)['late'], [])
        pages.edit.assert_awaited_once()

    async def test_on_time_paginated_non_clubs_refreshes_original_without_posting(self):
        from cogs.squad_plans import SquadPlans
        self.scheduled(mode='友誼賽')
        self.book.act(self.key, 5, 'leave')
        for uid in (6, 7, 8, 9, 10, 11):
            self.book.act(self.key, uid, 'join_only', generation=1)
        self.book.act(self.key, 5, 'late')
        self.cog.bot.get_channel = lambda cid: self.channel
        self.cog.refresh = SquadPlans.refresh.__get__(self.cog)
        self.original.edit = AsyncMock()
        i = self.click(5)
        pages = N(flags=discord.MessageFlags(ephemeral=True), edit=AsyncMock())
        i.followup.send.side_effect = [None, pages]
        await PlanView(self.cog, self.book.get(self.key)).handle(i, 'manage')
        view = i.edit_original_response.await_args.kwargs['view']
        self.assertIsNone(view.positions)
        self.assertTrue(all(c.kwargs['ephemeral'] for c in i.followup.send.await_args_list))
        reply = await self.press_time(view, view.on_time, i.edit_original_response.return_value.id)
        self.assertNotIn('意向', reply.edit_original_response.await_args.kwargs['content'])
        self.original.edit.assert_awaited_once()
        edited = self.original.edit.await_args.kwargs
        self.assertEqual(edited['allowed_mentions'].to_dict(), {'parse': []})
        self.assertIn('稍後到 0 人', str(edited['embed'].to_dict()))
        self.assertNotIn('改為準時', str(edited['view'].to_components()))
        pages.edit.assert_awaited_once()
        page = pages.edit.await_args.kwargs
        self.assertIn('2/2', page['content'])
        self.assertIn('已確認', page['embeds'][-1].author.name)
        self.assertEqual(page['allowed_mentions'].to_dict(), {'parse': []})
        self.assertFalse(self.book.get(self.key)['dirty'])

    async def test_on_time_hidden_or_stale_without_changing_consent(self):
        async def absent(uid):
            i = await self.manage(uid)
            reply = i.edit_original_response.await_args or i.response.send_message.await_args
            self.assertNotIn('改為準時', str(reply.kwargs['view'].to_components()))
        await absent(5)  # legacy plan
        self.scheduled()
        self.book.act(self.key, 2, 'join')
        for uid in (1, 2, 9, 999):
            await absent(uid)
        panel = await self.punctual()
        self.change(start=self.now + 7200)
        await absent(5)
        await self.press_time(*panel)
        self.cog.refresh.assert_not_awaited()
        self.assertIn(5, self.book.get(self.key)['unconfirmed'])
        self.book.act(self.key, 5, 'late')
        panel = await self.punctual()
        self.book.begin_voice_attempt(self.key, 1)
        await self.press_time(*panel)
        await absent(5)
        self.book.link_voice(self.key, 1, 707)
        await self.press_time(*panel)
        await absent(5)
        self.book.sync_session(self.key, 707, 'session')
        await self.press_time(*panel)
        await absent(5)
        self.cog.refresh.assert_not_awaited()
        self.assertEqual(self.book.get(self.key)['late'], [5])

    async def test_on_time_expiry_or_leave_during_fetch(self):
        self.scheduled()
        panel = await self.punctual()
        def expire(mid):
            panel[1].expires = 0
            return self.original
        self.fetch.side_effect = expire
        await self.press_time(*panel)
        self.assertEqual(self.book.get(self.key)['late'], [5])
        self.fetch.side_effect = None
        panel = await self.punctual()
        def rejoin(mid):
            self.book.act(self.key, 5, 'leave')
            self.book.act(self.key, 5, 'late')
            return self.original
        self.fetch.side_effect = rejoin
        await self.press_time(*panel)
        self.assertEqual(self.book.get(self.key)['late'], [5])
        self.cog.refresh.assert_not_awaited()

    async def test_on_time_failed_public_refresh_keeps_commit_and_private_feedback(self):
        self.scheduled()
        self.cog.refresh.return_value = False
        panel = await self.punctual()
        reply = await self.press_time(*panel)
        self.assertIn('未能確認更新', reply.edit_original_response.await_args.kwargs['content'])
        self.assertEqual(self.book.get(self.key)['late'], [])
        self.assertTrue(self.book.get(self.key)['dirty'])
        await self.press_time(*panel)
        self.cog.refresh.assert_awaited_once()

    async def test_on_time_rejects_other_generation_replaced_card_and_failed_write(self):
        self.scheduled()
        before = self.book.get(self.key)
        for changes in (dict(message=101), dict(revision=0),
                        dict(assembly=dict(before['assembly'], generation=2))):
            with self.assertRaises(ValueError):
                self.book.mark_on_time(dict(before, **changes), 5)
        with patch('features.squad_plans.atomic_write_json', side_effect=OSError):
            i = await self.press_time(*await self.punctual())
            self.assertTrue(i.followup.send.await_args.kwargs['ephemeral'])
        self.assertEqual(self.book.get(self.key), before)
        self.assertEqual(PlanBook(self.book.path, clock=lambda: self.now).get(self.key), before)
        panel = await self.punctual()
        self.book.act(self.key, 1, 'cancel')
        await self.press_time(*panel)
        self.cog.refresh.assert_not_awaited()
        self.assertEqual(self.book.get(self.key)['status'], 'cancelled')

    async def test_on_time_revocation_during_role_fetch_blocks_commit(self):
        self.scheduled()
        panel = await self.punctual()
        before = self.book.path.read_bytes()

        def revoke():
            self.guild.get_member(5)._update({'roles': []})
            return self.guild.roles

        self.roles.side_effect = revoke
        reply = await self.press_time(*panel)
        self.assertEqual(self.book.path.read_bytes(), before)
        self.cog.refresh.assert_not_awaited()
        reply.edit_original_response.assert_not_awaited()
        self.assertTrue(reply.followup.send.await_args.kwargs['ephemeral'])

    async def test_on_time_does_not_reveal_next_page_after_access_or_version_change(self):
        for stage in ('refresh', 'private', 'version'):
            with self.subTest(stage=stage):
                self.scheduled()
                for uid in range(6, 12):
                    self.book.act(self.key, uid, 'join')
                self.book.act(self.key, 5, 'leave')
                self.book.act(self.key, 5, 'late')
                opening = self.click(5)
                pages = N(flags=discord.MessageFlags(ephemeral=True), edit=AsyncMock())
                opening.followup.send.side_effect = [None, pages]
                await PlanView(self.cog, self.book.get(self.key)).handle(opening, 'manage')
                view = opening.edit_original_response.await_args.kwargs['view']
                button = view.on_time
                click = self.click(5, button.message_id, True)
                click.data = {'custom_id': button.custom_id}

                def change(*args, **kwargs):
                    if stage == 'version':
                        self.book.act(self.key, 6, 'leave')
                    else:
                        self.guild.get_member(5)._update({'roles': []})
                    return True

                if stage == 'refresh':
                    self.cog.refresh.side_effect = change
                else:
                    click.edit_original_response.side_effect = change
                await button.callback(click)
                self.assertEqual(self.book.get(self.key)['late'], [])
                pages.edit.assert_not_awaited()
                if stage == 'refresh':
                    click.edit_original_response.assert_not_awaited()
                    self.assertNotIn('意向', str(click.followup.send.await_args))
                    self.assertTrue(click.followup.send.await_args.kwargs['ephemeral'])

    async def test_two_players_same_position_change_refresh_and_withdraw(self):
        before = self.book.path.read_bytes()
        original = card(self.book.get(self.key)).to_dict()
        a, intro = await self.panel(1)
        b, _ = await self.panel(2)
        self.assertIn('可能推斷', intro)
        self.assertIn('不鎖位', intro)
        self.assertIn('兩小時', intro)
        self.assertEqual([o.value for o in a.positions.controls[0].options],
                         'GK CB LB RB CDM CM CAM LM RM LW RW ST flex withdraw'.split())
        self.assertLessEqual(len(a.to_components()), 5)
        await asyncio.gather(self.choose(a, 'ST'), self.choose(b, 'ST'))
        self.assertIn('ST × 2', await self.choose(a))
        c, _ = await self.panel(3)
        late, _ = await self.panel(5)
        await self.choose(c, 'CM')
        await self.choose(late, 'CB')
        text = await self.choose(b)
        self.assertIn('準時意向　CM × 1、ST × 2、未選 × 1', text)
        self.assertIn('稍後到　CB × 1', text)
        self.assertIn('原班另 1 人位置未知', text)
        self.assertNotIn('欠龍門', text)
        self.assertNotIn('<@', text)
        await self.choose(a, 'GK')
        changed = await self.choose(b)
        self.assertIn('你：ST', changed)
        self.assertIn('GK × 1、CM × 1、ST × 1、未選 × 1', changed)
        self.assertIn('可補位 × 1', await self.choose(b, 'flex'))
        self.assertIn('你：未選', await self.choose(b, 'withdraw'))
        saved = json.loads(self.book.path.read_bytes())
        self.assertRegex(saved.pop('fc_choices_v1'), '^[0-9a-f]{64}$')
        self.assertEqual(saved, json.loads(before))
        self.assertEqual(card(self.book.get(self.key)).to_dict(), original)
        self.book.act(self.key, 5, 'join')
        self.assertIn('稍後到　無', await self.choose(a))
        self.assertIn('準時意向　GK × 1、CB × 1', await self.choose(late))

    async def test_observer_admin_and_unrelated_modes_unchanged(self):
        for actor in (9, 999):
            i = await self.manage(actor)
            self.assertIsNone(i.response.send_message.await_args.kwargs['view'].positions)
        for mode in ('Clubs Rush', 'UT Rush', '友誼賽', 'Clubs', '隨意'):
            self.change(mode=mode)
            i = await self.manage(1)
            self.assertIsNone(i.response.send_message.await_args.kwargs['view'].positions)
        self.change(game='NBA 2K', mode='Clubs 球會')
        i = await self.manage(1)
        self.assertIsNone(i.response.send_message.await_args.kwargs['view'].positions)
        self.fetch.assert_not_awaited()

    def change(self, **updates):
        p = self.book.get(self.key)
        fields = {k: p[k] for k in ('game', 'mode', 'start', 'party', 'capacity')}
        self.book.act(self.key, 1, 'edit', changes=fields | updates)

    async def test_leave_rejoin_edit_reconfirm_and_source_change(self):
        host, _ = await self.panel(1)
        view, _ = await self.panel(2)
        await self.choose(host, 'ST')
        await self.choose(view, 'ST')
        self.book.act(self.key, 2, 'leave')
        self.book.act(self.key, 2, 'join')
        (await self.act(view, 'GK')).edit_original_response.assert_not_awaited()
        self.assertIn('ST × 1', await self.choose(host))
        self.change(start=self.now + 7200)
        self.assertFalse(self.book.positions.entries)
        i = await self.manage(2)
        self.assertIsNone(i.response.send_message.await_args.kwargs['view'].positions)
        self.book.act(self.key, 2, 'join')
        new, summary = await self.panel(2)
        self.assertIn('準時意向　未選 × 2', summary)
        await self.choose(new, 'LW')
        self.book.publish(self.key, 90)
        self.book.publish(self.key, 88)
        (await self.act(new, 'GK')).edit_original_response.assert_not_awaited()
        self.assertFalse(self.book.positions.entries)

    async def test_private_identity_replay_and_parallel_choices(self):
        old, _ = await self.panel(2)
        view, _ = await self.panel(2)
        (await self.act(old, 'GK')).edit_original_response.assert_not_awaited()
        for kwargs in (dict(uid=3), dict(uid=999), dict(private=False), dict(message=800)):
            (await self.act(view, 'GK', **kwargs)).edit_original_response.assert_not_awaited()
        button = view.positions.controls[0]
        (await self.act(view, 'arbitrary')).edit_original_response.assert_not_awaited()
        i = self.click(2, view.positions.message_id, True)
        i.data = {'custom_id': view.cancel.custom_id}
        self.assertFalse(await view.interaction_check(i))
        pair = await asyncio.gather(*(self.act(view, v, control=button) for v in ['CM', 'ST']))
        self.assertEqual(sum(i.edit_original_response.await_count for i in pair), 1)
        await self.choose(view, 'withdraw')
        (await self.act(view, 'GK', control=button)).edit_original_response.assert_not_awaited()
        self.assertIn('未選 × 4', await self.choose(view))

    async def test_fresh_source_permissions_and_membership_during_await(self):
        view, _ = await self.panel(2)
        for obj, attr, replacement in (
                (self.original, 'id', 42), (self.original, 'author', N(id=11)),
                (self.original, 'webhook_id', 17), (self.channel, 'category_id', 111),
                (self.channel, 'id', FC + 1),
                (self.fresh, 'side_effect', lambda uid: self.member(3)),
                (self.fresh, 'side_effect', lambda uid: self.member(uid, False)),
                (self.roles, 'return_value', [self.guild.default_role]),
                (self.fetch, 'side_effect', TimeoutError())):
            with self.subTest(attr=attr):
                original = getattr(obj, attr)
                setattr(obj, attr, replacement)
                denied = await self.act(view, 'CB')
                denied.edit_original_response.assert_not_awaited()
                setattr(obj, attr, original)
                self.assertEqual(denied.followup.send.await_args.args[0], STALE)
        old = self.guild.get_role(config.VERIFIED_ROLE_ID)
        self.roles.return_value = [self.guild.default_role, discord.Role(guild=self.guild, state=self.state,
            data=dict(id=str(old.id), name=old.name, permissions=str(discord.Permissions(view_channel=True).value)))]
        (await self.act(view)).edit_original_response.assert_not_awaited()
        self.roles.return_value = self.guild.roles

        async def rejoin(message):
            self.book.act(self.key, 2, 'leave')
            self.book.act(self.key, 2, 'join')
            return self.original

        self.fetch.side_effect = rejoin
        (await self.act(view, 'CB')).edit_original_response.assert_not_awaited()
        self.fetch.side_effect = None
        self.assertNotIn('CB ×', (await self.panel(1))[1])

    async def test_group_pagination_keeps_controls_only_on_private_management(self):
        for uid in range(6, 10):
            self.book.act(self.key, uid, 'join')
        i = await self.manage(2)
        manage = i.edit_original_response.await_args
        reminder, roster = i.followup.send.await_args_list
        self.assertNotIn('embeds', manage.kwargs)
        self.assertNotIn('意向', reminder.args[0])
        self.assertEqual(len(roster.kwargs['embeds']), 6)
        pages = roster.kwargs['view']
        self.assertFalse(any(isinstance(c, discord.ui.Select) for c in pages.children))
        turn = self.click(2, 234, True)
        await pages.forward.callback(turn)
        second = turn.edit_original_response.await_args.kwargs
        self.assertEqual(len(second['embeds']), 3)
        self.assertNotIn('意向', second['content'])
        self.assertIn('未選 × 7', await self.choose(manage.kwargs['view'], 'ST'))

    async def test_live_gathering_and_cancel(self):
        self.now += 3600
        self.book.expire()
        self.assertEqual(self.book.get(self.key)['status'], 'due')
        host, _ = await self.panel(1)
        await self.choose(host, 'CM')
        p = self.book.link_voice(self.key, 1, 700)
        update_room_panels(self.cog, p)
        view, summary = await self.panel(2)
        self.assertIn('CM × 1', summary)
        await self.choose(view, 'GK')
        private = N(guild=self.guild, edit=AsyncMock())
        host.watch(private)
        original = host.positions.controls[0]
        live = self.book.sync_session(self.key, 700, 'game')
        update_room_panels(self.cog, live)
        await host.refresh_task
        self.assertNotIn('意向', private.edit.await_args.kwargs['content'])
        self.assertNotIn(original, host.children)
        (await self.act(view, 'ST')).edit_original_response.assert_not_awaited()
        self.assertFalse(self.book.positions.entries)
        key = self.create(91)
        self.original.id = 91
        owner, _ = await self.panel(1, key=key, message=91)
        await self.choose(owner, 'GK')
        self.book.act(key, 1, 'cancel')
        self.assertFalse(self.book.positions.entries)
        (await self.act(owner, 'ST')).edit_original_response.assert_not_awaited()

    async def test_gathering_mode_change_and_deadline_without_status_change(self):
        p = self.book.link_voice(self.key, 1, 700)
        host, _ = await self.panel(1)
        await self.choose(host, 'GK')
        p = self.book.edit_live(p, 1, mode='Clubs Rush')
        self.assertFalse(self.book.positions.entries)
        p = self.book.edit_live(p, 1, mode='Clubs 球會')
        (await self.act(host, 'CM')).edit_original_response.assert_not_awaited()
        self.now = deadline(p) - 1
        view, _ = await self.panel(2)
        await self.choose(view, 'CB')
        self.now += 2
        self.book.expire()
        self.assertEqual(self.book.get(self.key)['status'], 'gathering')
        self.assertFalse(self.book.positions.entries)
        (await self.act(view, 'GK')).edit_original_response.assert_not_awaited()

    async def test_bounded_ttl_and_ticket_rotation_across_restart(self):
        view, _ = await self.panel(2)
        await self.choose(view, 'GK')
        with patch('features.plan_positions.LIMIT', 1):
            i = await self.manage(3)
            self.assertIsNone(i.edit_original_response.await_args.kwargs['view'].positions)
        self.now += TTL - 1
        self.assertIn('GK × 1', await self.choose(view))
        self.now += 1
        (await self.act(view, 'ST')).edit_original_response.assert_not_awaited()
        renewed, summary = await self.panel(2)
        self.assertIn('你：未選', summary)
        await self.choose(renewed, 'LB')
        self.cog.book = self.book = PlanBook(self.book.path, clock=lambda: self.now)
        (await self.act(renewed, 'GK')).edit_original_response.assert_not_awaited()
        self.assertIn('你：LB', (await self.panel(2))[1])
        self.now += TTL
        self.book.expire()
        self.assertFalse(list(self.book.path.parent.glob('*.fc-*.tmp')))
        self.assertNotIn('fc_choices_v1', self.book.state)
        self.assertFalse(PlanBook(self.book.path, clock=lambda: self.now).positions.entries)

    def reboot(self):
        self.cog.book = self.book = PlanBook(self.book.path, clock=lambda: self.now)

    async def test_restart_reauthorizes_and_does_not_replay_consent(self):
        a, intro = await self.panel(2)
        self.assertIn('選位即同意', intro)
        self.assertNotIn('fc_choices_v1', self.book.state)
        await self.choose(a, 'ST')
        self.now += 300
        b, _ = await self.panel(3)
        await self.choose(b, 'GK')
        self.reboot()
        with patch.object(self.original, 'webhook_id', 42):
            denied = await self.manage(2)
            self.assertNotIn('ST', denied.edit_original_response.await_args.kwargs['content'])
        fresh, text = await self.panel(2)
        self.assertIn('你：ST', text)
        self.assertIn('GK × 1', text)
        (await self.act(a, 'CM')).edit_original_response.assert_not_awaited()
        (await self.act(fresh, 'CM', uid=3)).edit_original_response.assert_not_awaited()
        self.now += TTL - 300
        self.reboot()
        self.assertIn('你：未選', (await self.panel(2))[1])
        self.book.expire()
        self.reboot()
        current, text = await self.panel(3)
        self.assertIn('你：GK', text)
        self.assertNotIn('ST ×', text)
        await self.choose(current, 'withdraw')
        self.reboot()
        self.assertFalse(self.book.positions.entries)
        self.assertFalse(list(self.book.path.parent.glob('*.fc-*.tmp')))

    async def test_no_resurrection_on_rejoin_or_failed_commit(self):
        a, _ = await self.panel(2)
        await self.choose(a, 'ST')
        before = self.book.path.read_bytes()
        for target in ('features.squad_plans.atomic_write_json',
                       'features.plan_position_store.atomic_write_json'):
            with patch(target, side_effect=OSError):
                denied = await self.act(a, 'CM')
                denied.edit_original_response.assert_not_awaited()
                self.assertEqual(self.book.path.read_bytes(), before)
                self.assertEqual(self.book.positions.entries[self.key, 2].choice, 'ST')
        self.reboot()
        self.assertIn('你：ST', (await self.panel(2))[1])
        self.book.act(self.key, 2, 'leave')
        self.book.act(self.key, 2, 'join')
        self.reboot()
        self.assertIn('你：未選', (await self.panel(2))[1])
        self.assertNotIn('fc_choices_v1', self.book.state)

    async def test_legacy_card_without_revision_can_open_roster_but_not_select(self):
        raw = json.loads(self.book.path.read_bytes())
        raw['plans'][self.key].pop('revision')
        self.book.path.write_text(json.dumps(raw))
        self.reboot()
        view, intro = await self.panel(2)
        self.assertIsNone(view.positions)
        self.assertNotIn('今場踢咩位', intro)
        self.assertNotIn('fc_choices_v1', self.book.state)

    async def test_crash_before_pointer_commit_and_after_replacement(self):
        view, _ = await self.panel(2)
        await self.choose(view, 'RB')
        before = self.book.path.read_bytes()
        with patch('features.squad_plans.atomic_write_json', side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.book.positions.apply(self.book, self.book.get(self.key), 2,
                    page=self.book.positions.entries[self.key, 2].ticket, value='CM')
        self.assertEqual(self.book.path.read_bytes(), before)
        self.assertEqual(len(list(self.book.path.parent.glob('*.fc-*.tmp'))), 2)
        self.reboot()
        current, text = await self.panel(2)
        self.assertIn('你：RB', text)
        with patch('features.plan_position_store.retire', side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.book.positions.apply(self.book, self.book.get(self.key), 2,
                    page=self.book.positions.entries[self.key, 2].ticket, value='CB')
        self.reboot()
        self.assertIn('你：CB', (await self.panel(2))[1])
        self.assertEqual(len(list(self.book.path.parent.glob('*.fc-*.tmp'))), 1)

    async def test_simultaneous_plans_are_isolated(self):
        first, _ = await self.panel(1)
        await self.choose(first, 'GK')
        second = self.create(101)
        self.original.id = 101
        other, summary = await self.panel(1, key=second, message=101)
        self.assertNotIn('GK ×', summary)
        await self.choose(other, 'ST')
        self.original.id = 88
        self.assertNotIn('ST ×', await self.choose(first))

    async def test_fc_rename_requires_the_exact_active_chat_on_both_checks(self):
        parent = self.channel.category
        plan = self.book.get(self.key)
        for name in ('fc-吹水組隊💬', 'fc-聊天組隊💬', '搵人開黑🎮'):
            self.channel.name = name
            self.assertTrue(await authorize(self.cog, self.click(1), plan))
        other = discord.TextChannel(state=self.state, guild=self.guild, data=dict(
            id=str(FC + 1), name=self.channel.name, type=0, position=0, parent_id=parent.id))
        self.route.return_value = other
        self.assertFalse(await authorize(self.cog, self.click(1), plan))
        self.route.return_value = self.channel
        parent.name = '封存 FC'
        self.assertFalse(await authorize(self.cog, self.click(1), plan))

    async def test_open_denied_on_wrong_original_or_fresh_category_and_at_start_race(self):
        i = await self.manage(1, message=999)
        self.assertNotIn('view', i.response.send_message.await_args.kwargs)
        self.fetch.assert_not_awaited()
        other = discord.TextChannel(state=self.state, guild=self.guild, data=dict(
            id=str(FC), name=self.channel.name, type=0, position=0, parent_id=123))
        self.route.return_value = other
        i = await self.manage(2)
        self.assertEqual(i.edit_original_response.await_args.kwargs['content'], STALE)
        self.route.return_value = self.channel
        self.book.link_voice(self.key, 1, 700)

        async def start(message):
            self.book.sync_session(self.key, 700, 'started')
            return self.original

        self.fetch.side_effect = start
        i = await self.manage(2)
        self.assertEqual(i.edit_original_response.await_args.kwargs['content'], STALE)
        self.assertFalse(self.book.positions.entries)

    async def test_deferred_original_retains_guild_for_automatic_room_controls(self):
        from discord.webhook.async_ import async_context
        i = self.click(1)
        i._state, i._session, i.application_id, i.token = self.state, None, 99, 'fixture'
        i.edit_original_response = discord.Interaction.edit_original_response.__get__(i)
        adapter = N(edit_original_interaction_response=AsyncMock(return_value=dict(
            id='123', channel_id=str(FC), type=0, content='', flags=64, attachments=[], embeds=[],
            edited_timestamp=None, pinned=False, mention_everyone=False, tts=False,
            author=dict(id='99', username='bot', discriminator='0', avatar=None, bot=True))))
        token = async_context.set(adapter)
        self.addCleanup(async_context.reset, token)
        await PlanView(self.cog, self.book.get(self.key)).handle(i, 'manage')
        i.followup.send.assert_not_awaited()
        host, = self.cog.room_panels
        self.addCleanup(host.stop)
        self.assertIsInstance(host.private_reply, discord.InteractionMessage)
        self.assertIs(host.private_reply.guild, self.guild)
        self.assertEqual(host.positions.message_id, 123)
        update_room_panels(self.cog, self.book.link_voice(self.key, 1, 700))
        update_room_panels(self.cog, self.book.sync_session(self.key, 700, 'session'))
        await host.refresh_task
        self.assertEqual(adapter.edit_original_interaction_response.await_count, 2)
        payload = adapter.edit_original_interaction_response.await_args.kwargs['payload']
        self.assertIn('語音已開局', payload['content'])
        self.assertNotIn('意向', payload['content'])
        self.assertNotIn('踢位', str(payload['components']))

    async def test_match_navigation_during_and_after_update(self):
        self.change(capacity=7)
        view, _ = await self.panel(1)
        i = self.click(1, view.positions.message_id, True)
        started, finish = asyncio.Event(), asyncio.Event()

        async def pause(mid):
            started.set()
            await finish.wait()
            return self.original

        self.fetch.side_effect = pause
        with patch('features.tonight_matching_ui.open_matching', new=AsyncMock()) as matching:
            selection = asyncio.create_task(self.choose(view, 'GK'))
            await asyncio.wait_for(started.wait(), 2)
            try:
                await view.match_button.callback(i)
                matching.assert_not_awaited()
                self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])
            finally:
                finish.set()
            await selection
            old = view.positions.controls[0]
            await view.match_button.callback(self.click(1, view.positions.message_id, True))
            matching.assert_awaited_once()
            self.assertTrue(view.is_finished())
            (await self.act(view, 'CM', control=old)).edit_original_response.assert_not_awaited()
            self.assertIn('GK × 1', (await self.panel(2))[1])

    async def test_lost_private_edit_does_not_replay_or_hide_committed_choice(self):
        for value, found in [('GK', True), ('withdraw', False)]:
            host, _ = await self.panel(1)
            i = self.click(1, host.positions.message_id, True)
            i.edit_original_response.side_effect = TimeoutError()
            item = host.positions.controls[0]
            i.data = dict(custom_id=item.custom_id, values=[value])
            await item.callback(i)
            i.followup.send.assert_awaited_once()
            self.assertTrue(i.followup.send.await_args.kwargs['ephemeral'])
            self.assertIn('重新開啟名單', i.followup.send.await_args.args[0])
            (await self.act(host, 'ST', control=item)).edit_original_response.assert_not_awaited()
            summary = (await self.panel(2))[1]
            self.assertEqual('GK ×' in summary, found)
            self.assertNotIn('ST ×', summary)
