"""Exercise the member's scheduled preview with synthetic Discord transport."""
from copy import copy
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from cogs.squad_plans import SquadPlans
from features.plan_delivery_ui import Draft
from features.plan_services import AccessError, fresh_source
from test_squad_interest_card import InterestFixture


class LegacyScheduledDraftTests(InterestFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.channel.category = SimpleNamespace(id=50, name='EA SPORTS FC')
        self.guild.get_channel = lambda cid: self.channel if cid == self.channel.id else None
        self.cog.choose_destination = lambda i: SquadPlans.choose_destination(self.cog, i)
        self.enterContext(patch('cogs.squad_plans.is_verified_member', return_value=True))
        self.enterContext(patch('cogs.squad_plans.parse_start', return_value=int(self.now + 3600)))
        self.enterContext(patch('features.member_activity.complete_task', new=AsyncMock()))

    async def modes(self):
        home = self.interaction()
        await SquadPlans.menu_entry(self.cog, home)
        menu = home.response.send_message.await_args.kwargs['view']
        choose = self.interaction()
        self.assertTrue(await menu.interaction_check(choose))
        await menu.scheduled.callback(choose)
        return choose.response.send_message.await_args.kwargs['view']

    async def open_form(self):
        modes = await self.modes()
        mode = next(b for b in modes.children if b.label == 'Clubs 球會')
        click = self.interaction()
        await mode.callback(click)
        if click.response.send_message.await_count:
            times = click.response.send_message.await_args.kwargs['view']
            click = self.interaction()
            await times.children[-1].callback(click)
        form = click.response.send_modal.await_args.args[0]
        form.start._value = '明天 21:00'
        return form

    async def preview(self):
        form = await self.open_form()
        submit = self.interaction()
        await form.on_submit(submit)
        submit.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        draft = submit.edit_original_response.await_args.kwargs['view']
        self.assertIsInstance(draft, Draft)
        self.assertIn('<#30>', draft.summary())
        self.channel.send.assert_not_awaited()
        return draft

    async def assert_blocked(self, draft):
        click = self.interaction()
        with patch.object(self.book, 'create', side_effect=ValueError('unexpected create')) as create:
            await draft.publish.callback(click)
            create.assert_not_called()
        self.channel.send.assert_not_awaited()
        self.assertFalse(self.book.all())
        reply = click.followup.send.await_args
        self.assertTrue(reply.kwargs['ephemeral'])
        self.assertIn('重新選擇', reply.args[0])

    async def test_cached_channel_changes_while_preview_is_open(self):
        for name in ('一般', '最新開黑', '公海吹水', 'fc-聊天組隊💬', 'other-吹水組隊'):
            with self.subTest(name=name):
                draft = await self.preview()
                with patch.object(self.channel, 'name', name):
                    await self.assert_blocked(draft)

    async def test_fresh_destination_differs_from_preview(self):
        for field, value in [('name', '一般'), ('id', 31), ('category_id', 51)]:
            with self.subTest(field=field):
                draft = await self.preview()
                fresh = copy(self.channel)
                setattr(fresh, field, value)
                with patch('features.plan_services.fresh_source', return_value=(self.owner, fresh)):
                    await self.assert_blocked(draft)

    async def test_destination_changes_during_last_permission_check(self):
        draft = await self.preview()

        async def changed(uid):
            self.assertTrue(self.cog.lock.locked())
            self.channel.name = '一般'
            return SimpleNamespace(id=uid)

        self.guild.fetch_member.side_effect = changed
        await self.assert_blocked(draft)
        self.guild.fetch_member.assert_awaited_once()

    async def test_gateway_change_after_rest_snapshot_blocks_creation(self):
        for phase in ('roles', 'bot', 'deleted'):
            with self.subTest(phase=phase):
                draft = await self.preview()
                cached = copy(self.channel)

                async def roles():
                    if phase == 'roles':
                        cached.name = '一般'
                    return []

                async def member(uid):
                    if uid == self.owner.id:
                        return self.owner
                    if phase == 'bot':
                        cached.name = '一般'
                    return self.guild.me

                self.guild.fetch_roles = AsyncMock(side_effect=roles)
                self.guild.fetch_member = AsyncMock(side_effect=member)
                self.guild.fetch_channel = AsyncMock(return_value=self.channel)
                latest = None if phase == 'deleted' else cached
                with patch('features.plan_services.fresh_source', new=fresh_source), \
                        patch.object(self.guild, 'get_channel', return_value=latest), \
                        patch.object(self.bot, 'get_channel', return_value=latest):
                    await self.assert_blocked(draft)
                    self.guild.fetch_roles.assert_awaited_once()
                    self.assertEqual(self.channel.name, 'fc-吹水組隊💬')

    async def test_revoked_access_and_retry_cannot_publish(self):
        draft = await self.preview()
        click = self.interaction()
        with patch('features.plan_services.fresh_source', side_effect=AccessError('denied')):
            await draft.publish.callback(click)
        self.assertIsNone(click.edit_original_response.await_args.kwargs['view'])
        await draft.publish.callback(self.interaction())
        self.channel.send.assert_not_awaited()
        self.assertFalse(self.book.all())

    async def test_valid_legacy_destination_still_posts_only_once(self):
        draft = await self.preview()
        self.channel.name = 'fc-吹水組隊'
        await draft.publish.callback(self.interaction())
        await draft.publish.callback(self.interaction())
        self.channel.send.assert_awaited_once()
        self.assertEqual([p['channel'] for p in self.book.all()], [30])

    async def assert_no_preview(self, form):
        submit = self.interaction()
        await form.on_submit(submit)
        submit.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        reply = submit.edit_original_response.await_args.kwargs
        self.assertIsNone(reply['view'])
        self.assertIn('重新選擇', reply['content'])
        self.channel.send.assert_not_awaited()
        self.assertFalse(self.book.all())

    async def test_destination_changes_while_entering_time(self):
        for field, value in [('name', '一般'), ('name', '公海吹水'), ('name', '其他-吹水組隊'),
                             ('name', 'fc-聊天組隊💬'), ('category_id', 51), ('id', 31)]:
            with self.subTest(field=field, value=value):
                form = await self.open_form()
                with patch.object(self.channel, field, value):
                    await self.assert_no_preview(form)

    async def test_form_checks_both_rest_and_gateway_before_preview(self):
        for source in ('rest', 'gateway', 'missing'):
            with self.subTest(source=source):
                form = await self.open_form()
                changed = copy(self.channel)
                changed.name = '一般'
                fresh = changed if source == 'rest' else self.channel
                cached = {'rest': self.channel, 'gateway': changed, 'missing': None}[source]
                with patch('features.plan_services.fresh_source', return_value=(self.owner, fresh)), \
                        patch.object(self.guild, 'get_channel', return_value=cached):
                    await self.assert_no_preview(form)

    async def test_rename_while_choosing_mode_does_not_rebind_form(self):
        modes = await self.modes()
        mode = next(b for b in modes.children if b.label == 'Clubs 球會')
        click = self.interaction()
        self.channel.name = '一般'
        await mode.callback(click)
        click.response.send_modal.assert_not_awaited()
        self.assertTrue(click.response.send_message.await_args.kwargs['ephemeral'])
        self.assertIsNone(click.response.send_message.await_args.kwargs.get('view'))

    async def test_cosmetic_rename_during_form_keeps_original_destination(self):
        form = await self.open_form()
        self.channel.name = 'fc-吹水組隊'
        submit = self.interaction()
        await form.on_submit(submit)
        draft = submit.edit_original_response.await_args.kwargs['view']
        self.assertIsInstance(draft, Draft)
        await draft.publish.callback(self.interaction())
        self.channel.send.assert_awaited_once()
        self.assertEqual([p['channel'] for p in self.book.all()], [30])

    async def test_picker_and_suggested_times_cannot_switch_to_another_valid_prefix(self):
        from cogs.squad_plans import PlanChannelView, ScheduledChoices
        picker = PlanChannelView(self.cog, self.owner.id, [self.channel]).children[0]
        picker._values = [str(self.channel.id)]
        manual = ScheduledChoices(self.cog, self.channel, self.owner.id, [], {}, personal=False).children[0]
        self.channel.name = 'other-吹水組隊💬'
        for button in (picker, manual):
            with self.subTest(button=type(button).__name__):
                click = self.interaction()
                await button.callback(click)
                click.response.send_modal.assert_not_awaited()
                reply = click.response.send_message.await_args.kwargs
                self.assertTrue(reply['ephemeral'])
                self.assertIsNone(reply.get('view'))

    async def test_registered_fc_still_follows_id_during_form_and_preview(self):
        import discord
        from features.squad_game_chat import SPORTS
        cid, parent = next((cid, p) for cid, (p, slug, _) in SPORTS.items() if slug == 'fc')
        self.channel.id, self.channel.category_id, self.channel.category.id = cid, parent, parent
        self.channel.type = discord.ChannelType.text
        self.routes[str(parent)] = cid
        form = await self.open_form()
        self.channel.name = '週末開波'
        submit = self.interaction(channel_id=cid)
        await form.on_submit(submit)
        draft = submit.edit_original_response.await_args.kwargs['view']
        self.assertIsInstance(draft, Draft)
        self.channel.name = '今晚球會'
        await draft.publish.callback(self.interaction(channel_id=cid))
        self.channel.send.assert_awaited_once()
        self.assertEqual([p['channel'] for p in self.book.all()], [cid])

    async def test_rebook_keeps_the_matched_destination_when_rebuilding_form(self):
        from core.private_source import Source
        from features.squad_reunion import RebookEntry
        for when, name, valid in [('before', '公海吹水', False), ('during', '公海吹水', False),
                                  ('during', 'other-吹水組隊', False), ('during', 'fc-吹水組隊', True)]:
            with self.subTest(when=when, name=name):
                self.channel.name = 'fc-吹水組隊💬'
                source = Source(self.owner.id, self.guild.id, self.channel.id, 300)
                seed = dict(game='EA SPORTS FC', mode='Clubs 球會', party=1)
                context = AsyncMock(return_value=(self.cog, self.channel, seed))
                entry = RebookEntry(SimpleNamespace(source=source, rebook_context=context), self.cog, self.channel)
                if when == 'before':
                    self.channel.name = name
                click = self.private()
                await entry.fill.callback(click)
                form = click.response.send_modal.await_args.args[0]
                form.start._value = '明天 21:00'
                self.channel.name = name
                submit = self.interaction()
                submit.response.is_done = lambda: bool(submit.response.defer.await_count)
                await form.on_submit(submit)
                context.assert_awaited_once_with(submit)
                reply = submit.edit_original_response.await_args.kwargs
                if valid:
                    self.assertIsInstance(reply['view'], Draft)
                else:
                    self.assertIsNone(reply['view'])
                    self.assertIn('重新選擇', reply['content'])
                self.channel.send.assert_not_awaited()
                self.assertFalse(self.book.all())
