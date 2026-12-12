"""Appreciation callbacks use synthetic participants and a temporary database only."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as N
import unittest
from unittest.mock import AsyncMock, patch

import discord
import config
from cogs.squad_cards import FootprintView
from core.private_source import Source
from features import squad_interest, squad_participants as store
from features.squad_thanks import THANKS, REFRESH_ID, RefreshThanks
from private_ui_fakes import attach
from quick_bar_fakes import interaction, member


class ThanksTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.object(store, 'STATS_DB', Path(temp.name) / 'stats.db'))
        self.guild = N(id=config.GUILD_ID)
        self.channel = N(id=100, send=AsyncMock(), permissions_for=lambda _: discord.Permissions.all())
        self.people = {uid: member(uid, guild=self.guild) for uid in (10, 11, 12)}
        for uid, player in self.people.items():
            player.roles = [N(id=config.VERIFIED_ROLE_ID, managed=True)]
            player.display_name = f'Player {uid}'
        self.i = interaction(self.people[10], guild=self.guild, channel=self.channel)
        self.i.guild_id = self.guild.id = config.GUILD_ID
        self.i.client.user.id = self.i.message.author.id = 99
        self.i.message.embeds = [discord.Embed(title='🏁 本局已結束，下次再戰！')]
        self.i.type = discord.InteractionType.component
        self.i.message.flags = discord.MessageFlags(ephemeral=True)
        attach(self.i, self.people)
        self.source = Source(10, self.guild.id, 100, 500)
        store.save(500, self.guild.id, 100, {'10': 'A', '11': 'B'})

    async def button(self):
        view = FootprintView(None, squad_interest.topic(self.guild.id, 'Game'))
        self.addCleanup(view.stop)
        await view.show_participants(self.i)
        result = self.i.followup.send.await_args.kwargs
        self.assertTrue(result['ephemeral'])
        if result['view']:
            self.addCleanup(result['view'].stop)
            return next((b for b in result['view'].children if b.label == '隊友讚賞'), None)

    def result(self):
        result = self.i.edit_original_response.await_args.kwargs
        self.assertEqual(result['allowed_mentions'].to_dict(), {'parse': []})
        self.channel.send.assert_not_awaited()
        self.i.message.edit.assert_not_awaited()
        return result

    async def open(self):
        button = await self.button()
        self.assertIsNotNone(button)
        await button.callback(self.i)
        view = self.result()['view']
        self.addCleanup(view.stop)
        return view

    async def test_public_ticket_opens_private_actions_without_enrolling_or_thanking(self):
        self.i.message.flags = discord.MessageFlags(ephemeral=False)
        view = FootprintView(None, squad_interest.topic(self.guild.id, 'Game'))
        self.addCleanup(view.stop)
        for label, expected in [('💛 隊友讚賞', '隊友讚賞'), ('🤝 今晚再玩？', '尚未表態')]:
            button = next(item for item in view.children if item.label == label)
            await button.callback(self.i)
            self.assertTrue(self.i.response.defer.await_args.kwargs['ephemeral'])
            self.assertIn(expected, self.result()['content'])
            self.addCleanup(self.result()['view'].stop)
        self.assertEqual(store.thanks(self.source)[1], set())

    async def choose(self, view, uid=11):
        select = next(item for item in view.children if isinstance(item, discord.ui.Select))
        select._values = [str(uid)]
        await select.callback(self.i)
        return select

    async def refresh(self, view):
        from bot import Bot
        button = next(item for item in view.children if isinstance(item, RefreshThanks))
        self.i.data = {'component_type': 2, 'custom_id': button.custom_id}
        await Bot.on_interaction(None, self.i)
        if self.i.edit_original_response.await_args is None:
            return None
        result = self.result()['view']
        if result:
            self.addCleanup(result.stop)
        return result

    async def test_refresh_recovers_after_store_expiry_and_restart_without_writes(self):
        from discord.ui.view import ViewStore
        from bot import Bot
        view = await self.open()
        other = await self.open()
        registry = ViewStore(state=None)
        registry.add_view(view, message_id=700)
        registry.add_view(other, message_id=701)
        button = next(item for item in view.children if isinstance(item, RefreshThanks))
        self.assertFalse(button.is_dispatchable())
        self.assertLessEqual(len(button.custom_id), 100)
        self.i.data = {'component_type': 2, 'custom_id': button.custom_id}
        self.i.edit_original_response.reset_mock()
        # Live dispatch cannot run a second callback alongside the global route.
        registry.dispatch_view(2, button.custom_id, self.i)
        await asyncio.sleep(0)
        self.i.edit_original_response.assert_not_awaited()
        old_select = next(item for item in view.children if isinstance(item, discord.ui.Select))
        old_select._values = ['11']
        view.expires = other.expires = 0
        # stop invokes the pinned library's actual remove_view callback.
        view.stop()
        other.stop()
        self.assertFalse(registry._views)
        store.thanks(replace(self.source, owner=11), 10)
        for restart in (False, True):
            if restart:
                registry = ViewStore(state=None)
                store.initialize.__wrapped__()
            self.i.response.is_done.return_value = False
            original = self.guild.fetch_member.side_effect

            async def after_ack(uid, original=original):
                self.assertTrue(self.i.response.is_done())
                return await original(uid)

            with patch.object(self.guild, 'fetch_member', AsyncMock(side_effect=after_ack)), \
                    patch.object(store, 'thanks', side_effect=AssertionError('refresh called writer')), \
                    patch.object(store, 'thanks_many', side_effect=AssertionError('refresh called writer')):
                registry.dispatch_view(2, button.custom_id, self.i)
                await Bot.on_interaction(None, self.i)
            renewed = self.result()['view']
            self.addCleanup(renewed.stop)
            self.assertIsNot(renewed, view)
            self.assertGreater(renewed.expires, 0)
            self.assertIn('收到 1 份', self.result()['content'])
            self.assertEqual(store.thanks_status(self.source), (set(), {11}))
        # Renewal never extends the original writer's absolute deadline.
        await old_select.callback(self.i)
        self.assertIsNone(self.result()['view'])
        self.assertEqual(store.thanks_status(self.source), (set(), {11}))
        await self.choose(renewed)
        self.assertEqual(store.thanks_status(self.source), ({11}, {11}))

    async def test_refresh_context_checks_live_and_expired(self):
        for expired in (False, True):
            view = await self.open()
            if expired:
                view.expires = 0
                view.stop()
            for attr, value in [('user', self.people[11]), ('guild_id', 1), ('channel_id', 101)]:
                with self.subTest(expired=expired, attr=attr), patch.object(self.i, attr, value):
                    self.i.edit_original_response.reset_mock()
                    self.guild.fetch_member.reset_mock()
                    await self.refresh(view)
                    self.i.edit_original_response.assert_not_awaited()
                    self.guild.fetch_member.assert_not_awaited()
            with patch.object(self.i.message, 'flags', discord.MessageFlags(ephemeral=False)):
                self.i.edit_original_response.reset_mock()
                await self.refresh(view)
                self.i.edit_original_response.assert_not_awaited()

    async def test_refresh_rechecks_canonical_footprint_role_and_visibility(self):
        for expired in (False, True):
            for change in ('role', 'bot', 'view', 'history', 'author', 'id', 'active', 'snapshot', 'missing'):
                with self.subTest(expired=expired, change=change):
                    view = await self.open()
                    if expired:
                        view.expires = 0
                        view.stop()
                    patches = {
                        'role': (self.people[10], 'roles', []),
                        'bot': (self.people[10], 'bot', True),
                        'view': (self.channel, 'permissions_for', lambda _: discord.Permissions(read_message_history=True)),
                        'history': (self.channel, 'permissions_for', lambda _: discord.Permissions(view_channel=True)),
                        'author': (self.i.message.author, 'id', 88),
                        'id': (self.i.message, 'id', 501),
                        'active': (self.i.message.embeds[0], 'title', '組隊中'),
                        'snapshot': (self.channel, 'fetch_message', AsyncMock(return_value=self.i.message)),
                        'missing': (self.channel, 'fetch_message', AsyncMock(side_effect=discord.NotFound(
                            N(status=404, reason='gone'), {'message': 'gone', 'code': 10008}))),
                    }
                    if change == 'snapshot':
                        store.save(500, self.guild.id, 100, {'11': 'B'})
                    with patch.object(*patches[change]):
                        renewed = await self.refresh(view)
                        self.assertIsNone(renewed)
                    store.save(500, self.guild.id, 100, {'10': 'A', '11': 'B'})
                    self.assertEqual(store.thanks_status(self.source), (set(), set()))

    async def test_refresh_ignores_unrouteable_old_and_malformed_ids(self):
        from bot import Bot
        for custom_id in ('62aaeb9d4e6a4d4bb6ff83811288166f', 'sqt:r:10:20:100:500:write',
                          'sqt:r:-1:20:100:500', 'sqt:r:10:20:100:0', None):
            self.i.data = {'component_type': 2, 'custom_id': custom_id}
            await Bot.on_interaction(None, self.i)
        self.i.edit_original_response.assert_not_awaited()
        self.i.response.defer.assert_not_awaited()
        self.guild.fetch_member.assert_not_awaited()
        largest = Source(*([18446744073709551615] * 4))
        button = RefreshThanks(largest, '重新整理')
        self.assertLessEqual(len(button.custom_id), 100)
        self.assertIsNotNone(REFRESH_ID.fullmatch(button.custom_id))

    async def test_private_entry_fixed_thanks_receipt_and_own_received_restart(self):
        view = await self.open()
        self.assertIn(THANKS, self.result()['content'])
        self.assertIn('0 份', self.result()['content'])
        select = await self.choose(view)
        self.assertIn('Player 11', self.result()['content'])
        self.assertIn('已記錄', self.result()['content'])
        self.assertNotIn('<@', self.result()['content'])
        self.assertEqual(store.thanks(self.source)[1], {11})
        await select.callback(self.i)
        self.assertIn('沒有重複', self.result()['content'])
        store.initialize.__wrapped__()
        self.i.user = self.people[11]
        await self.open()
        self.assertIn('1 份', self.result()['content'])
        self.assertEqual(store.thanks(replace(self.source, owner=11))[2], {10})

    async def test_no_button_for_unverified_nonparticipants_legacy_and_active_card(self):
        self.i.user = self.people[12]
        self.assertIsNone(await self.button())
        self.i.user = self.people[10]
        self.i.user.roles = []  # Even an Admin needs the verified role.
        self.assertIsNone(await self.button())
        self.i.user.roles = self.people[11].roles
        self.i.message.embeds[0].title = '組隊中'
        self.assertIsNone(await self.button())
        self.i.message.embeds[0].title = '🏁 本局已結束，下次再戰！'
        store.save(500, self.guild.id, 100, {'legacy': 'A'})
        self.assertIsNone(await self.button())

    async def test_current_target_role_visibility_history_departure_and_bot_rechecked(self):
        for change in ('role', 'view', 'history', 'departure', 'bot'):
            with self.subTest(change=change):
                view = await self.open()
                target = self.people[11]
                roles, bot = target.roles, target.bot
                permissions = self.channel.permissions_for
                if change == 'role': target.roles = []
                if change == 'view':
                    self.channel.permissions_for = lambda m: discord.Permissions(view_channel=m.id != 11, read_message_history=True)
                if change == 'history':
                    self.channel.permissions_for = lambda m: discord.Permissions(view_channel=True, read_message_history=m.id != 11)
                if change == 'departure': del self.people[11]
                if change == 'bot': target.bot = True
                await self.choose(view)
                self.assertIsNone(self.result()['view'])
                self.assertEqual(store.thanks(self.source)[1], set())
                target.roles, target.bot = roles, bot
                self.people[11] = target
                self.channel.permissions_for = permissions

    async def test_wrong_actor_public_wrong_channel_and_guild_rejected(self):
        view = await self.open()
        for kind in ('actor', 'public', 'channel', 'guild'):
            with self.subTest(kind=kind):
                if kind == 'actor': self.i.user = self.people[11]
                if kind == 'public': self.i.message.flags.ephemeral = False
                if kind == 'channel': self.i.channel_id = 101
                if kind == 'guild': self.i.guild_id = 1
                await self.choose(view)
                self.assertEqual(store.thanks(self.source)[1], set())
                self.i.user = self.people[10]
                self.i.message.flags.ephemeral = True
                self.i.channel_id = 100
                self.i.guild_id = self.guild.id
        self.assertEqual(self.i.response.send_message.await_count, 4)

    async def test_sender_revocation_snapshot_change_and_stale_panels_fail_closed(self):
        for change in ('role', 'source', 'snapshot', 'expiry'):
            with self.subTest(change=change):
                view = await self.open()
                if change == 'role': self.people[10].roles = []
                if change == 'source': self.i.message.author.id = 88
                if change == 'snapshot': store.save(500, self.guild.id, 100, {'10': 'A'})
                if change == 'expiry': view.expires = 0
                await self.choose(view)
                self.assertIsNone(self.result()['view'])
                self.assertEqual(store.thanks(self.source)[1], set())
                self.people[10].roles = self.people[11].roles
                self.i.message.author.id = 99
                store.save(500, self.guild.id, 100, {'10': 'A', '11': 'B'})

    async def test_forged_select_self_unknown_and_same_guild_nonparticipant(self):
        for uid in (10, 12, 999):
            view = await self.open()
            await self.choose(view, uid)
            self.assertIsNone(self.result()['view'])
            self.assertEqual(store.thanks(self.source)[1], set())

    async def test_concurrent_callbacks_and_storage_connections_are_idempotent(self):
        view = await self.open()
        select = next(item for item in view.children if isinstance(item, discord.ui.Select))
        select._values = ['11']
        await asyncio.gather(select.callback(self.i), select.callback(self.i))
        self.assertEqual(store.thanks(self.source)[1], {11})
        peer = replace(self.source, owner=11)
        with ThreadPoolExecutor(max_workers=8) as pool:
            receipts = list(pool.map(lambda _: store.thanks(peer, 10)[0], range(16)))
        self.assertEqual(receipts.count(True), 1)
        store.initialize.__wrapped__()
        self.assertFalse(store.thanks(peer, 10)[0])

    async def test_permission_revoked_during_recipient_lookup_prevents_insert(self):
        view = await self.open()
        from features import squad_thanks
        original = squad_thanks.fresh_access
        async def revoke(*args):
            self.people[11].roles = []
            return await original(*args)
        with patch.object(squad_thanks, 'fresh_access', side_effect=revoke):
            await self.choose(view)
        self.assertIsNone(self.result()['view'])
        self.assertEqual(store.thanks(self.source)[1], set())

    async def test_snapshot_changed_at_transaction_boundary_prevents_insert(self):
        view = await self.open()
        original = store.thanks
        def changed(source, recipient=None):
            store.save(500, self.guild.id, 100, {'10': 'A'})
            return original(source, recipient)
        with patch.object(store, 'thanks', side_effect=changed):
            await self.choose(view)
        self.assertIsNone(self.result()['view'])
        self.assertEqual(store.thanks(self.source)[1], set())

    async def test_lost_receipt_response_does_not_create_second_record(self):
        view = await self.open()
        self.i.edit_original_response.side_effect = OSError('lost response')
        with self.assertRaises(OSError):
            await self.choose(view)
        self.i.edit_original_response.side_effect = None
        store.initialize.__wrapped__()
        await self.open()
        self.assertEqual(store.thanks(self.source)[1], {11})
        self.assertFalse(store.thanks(self.source, 11)[0])

    async def test_pagination_all_targets_and_private_received_visibility(self):
        for uid in range(12, 42):
            player = member(uid, guild=self.guild)
            player.roles = self.people[10].roles
            player.display_name = f'Player {uid}'
            self.people[uid] = player
        store.save(500, self.guild.id, 100, {str(uid): 'old' for uid in self.people})
        store.thanks(replace(self.source, owner=11), 10)
        view = await self.open()
        seen = {option.value for option in view.children[0].options}
        self.assertEqual(len(seen), 20)
        await next(b for b in view.children if isinstance(b, discord.ui.Button) and b.label == '下一頁').callback(self.i)
        seen.update(option.value for option in view.children[0].options)
        self.assertEqual(seen, {str(uid) for uid in self.people if uid != 10})
        self.people[11].roles = []
        await self.refresh(view)
        self.assertIn('0 份', self.result()['content'])

    async def test_bulk_buttons_recheck_recipient_access_before_writing(self):
        from features import squad_thanks
        original = squad_thanks.fresh_access
        store.thanks(replace(self.source, owner=11), 10)
        for label in ('讚賞全場', '回讚（1 人）'):
            self.channel.permissions_for = lambda _: discord.Permissions.all()
            view = await self.open()
            button = next(b for b in view.children if getattr(b, 'label', '') == label)
            async def revoke(*args):
                self.channel.permissions_for = lambda m: discord.Permissions(
                    view_channel=m.id != 11, read_message_history=True)
                return await original(*args)
            with patch.object(squad_thanks, 'fresh_access', side_effect=revoke):
                await button.callback(self.i)
            self.assertIsNone(self.result()['view'])
            self.assertEqual(store.thanks(self.source)[1], set())

    async def test_reopen_shows_sent_separately_from_received(self):
        store.thanks(self.source, 11)
        await self.open()
        self.assertEqual(self.result()['content'].splitlines()[0], '💛 已讚賞本局全部 1 位隊友')
        self.assertNotIn('可選一位隊友', self.result()['content'])
        self.assertIn('收到 0 份讚賞', self.result()['content'])

    async def test_return_received_appreciation(self):
        store.thanks(replace(self.source, owner=11), 10)
        view = await self.open()
        button = next(b for b in view.children if getattr(b, 'label', '') == '回讚（1 人）')
        await button.callback(self.i)
        self.assertEqual(store.thanks(self.source)[1], {11})
        self.assertFalse(any(getattr(b, 'label', '') == '回讚（1 人）' for b in view.children))
        await button.callback(self.i)
        self.assertIn('新增 0 份', self.result()['content'])

    async def test_whole_team_across_pages_and_repeated_click(self):
        for uid in range(12, 35):
            player = member(uid, guild=self.guild)
            player.roles = self.people[10].roles
            player.display_name = f"Player {uid}"
            self.people[uid] = player
        store.save(500, self.guild.id, 100, {str(uid): 'old' for uid in self.people})
        store.thanks(self.source, 11)
        view = await self.open()
        button = next(b for b in view.children if getattr(b, 'label', '') == '讚賞全場')
        self.people[12].roles = []
        await button.callback(self.i)
        self.assertEqual(store.thanks(self.source)[1], set(self.people) - {10, 12})
        await button.callback(self.i)
        self.assertIn('新增 0 份', self.result()['content'])

    def test_storage_rejects_wrong_scope_legacy_self_and_nonparticipants(self):
        for source in (replace(self.source, guild=9), replace(self.source, channel=9),
                       replace(self.source, message=9), replace(self.source, owner=12)):
            with self.assertRaises(ValueError): store.thanks(source, 11)
        for uid in (10, 12, '11'):
            with self.assertRaises(ValueError): store.thanks(self.source, uid)
        store.save(501, self.guild.id, 100, {'10': 'A', '11': 'B'})
        self.assertTrue(store.thanks(self.source, 11)[0])
        self.assertTrue(store.thanks(replace(self.source, message=501), 11)[0])


    async def test_sender_access_revoked_after_target_fetch_and_changed_end_state(self):
        view = await self.open()
        from features import squad_thanks
        original = squad_thanks.fresh_access
        async def revoke(*args):
            result = await original(*args)
            self.channel.permissions_for = lambda m: discord.Permissions(
                view_channel=m.id != 10, read_message_history=True)
            return result
        with patch.object(squad_thanks, 'fresh_access', side_effect=revoke):
            await self.choose(view)
        self.assertIsNone(self.result()['view'])
        self.assertEqual(store.thanks(self.source)[1], set())
        self.channel.permissions_for = lambda _: discord.Permissions.all()
        view = await self.open()
        self.i.message.embeds[0].title = '組隊中'
        await self.choose(view)
        self.assertIsNone(self.result()['view'])
        self.assertEqual(store.thanks(self.source)[1], set())

    async def test_escaped_names_and_hong_kong_private_copy(self):
        self.people[11].display_name = '@everyone **Friendly**'
        with patch('features.plan_browse_ui.language', return_value='hk'):
            view = await self.open()
            self.assertIn('揀一位今局隊友', self.result()['content'])
            await self.choose(view)
        self.assertIn('嘅隊友讚賞', self.result()['content'])
        self.assertNotIn('@everyone', self.result()['content'])
        self.assertNotIn('**Friendly**', self.result()['content'])
