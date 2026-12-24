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

    async def preview(self):
        home = self.interaction()
        await SquadPlans.menu_entry(self.cog, home)
        menu = home.response.send_message.await_args.kwargs['view']
        choose = self.interaction()
        self.assertTrue(await menu.interaction_check(choose))
        await menu.scheduled.callback(choose)
        modes = choose.response.send_message.await_args.kwargs['view']
        mode = next(b for b in modes.children if b.label == 'Clubs 球會')
        click = self.interaction()
        await mode.callback(click)
        if click.response.send_message.await_count:
            times = click.response.send_message.await_args.kwargs['view']
            click = self.interaction()
            await times.children[-1].callback(click)
        form = click.response.send_modal.await_args.args[0]
        form.start._value = '明天 21:00'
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
