import asyncio
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from cogs.squad_cards import CardView, SquadCards
from features import squad_interest as store, squad_participants, tempvc_storage, voice_invites
from features.squad_notify_confirm import requires_confirmation
from quick_bar_fakes import interaction, member


class FCNotifyConfirmationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.patches = [patch.object(module, 'STATS_DB', Path(self.temp.name) / 'test.sqlite3')
                        for module in (store, squad_participants, tempvc_storage)]
        self.patches.append(patch('config.GUILD_ID', 1))
        for item in self.patches:
            item.start()
        tempvc_storage.init_tempvc_db()
        tempvc_storage.remember(20, 1, 10)
        self.guild = MagicMock(spec=discord.Guild)
        self.guild.id = 1
        self.people = {uid: member(uid, guild=self.guild) for uid in (10, 11, 12, 13, 14, 15)}
        for uid, person in self.people.items():
            person.display_name = f'Player {uid}'
        self.people[13].bot = True
        self.guild.fetch_member = AsyncMock(side_effect=lambda uid: self.people.get(uid))
        self.guild.get_member.side_effect = lambda uid: self.people.get(uid)
        self.voice = MagicMock(spec=discord.VoiceChannel)
        self.voice.id, self.voice.guild = 20, self.guild
        self.voice.category = types.SimpleNamespace(name='EA SPORTS FC')
        self.voice.category_id = 40
        self.voice.members = [self.people[10]]
        self.voice.permissions_for.return_value = discord.Permissions(view_channel=True, connect=True)
        self.destination = MagicMock(spec=discord.TextChannel)
        self.destination.id, self.destination.guild = 30, self.guild
        self.destination.permissions_for.return_value = discord.Permissions(view_channel=True, read_message_history=True)
        self.message = types.SimpleNamespace(id=99, author=types.SimpleNamespace(id=42), content='',
                                             embeds=[], edit=AsyncMock())
        self.destination.fetch_message = AsyncMock(return_value=self.message)
        self.destination.send = AsyncMock(return_value=types.SimpleNamespace(id=501))
        self.guild.fetch_channel = AsyncMock(side_effect=lambda uid: self.voice if uid == 20 else self.destination)
        self.guild.voice_channels = [self.voice]
        self.guild.afk_channel = None
        self.cog = object.__new__(SquadCards)
        self.cog.lock = asyncio.Lock()
        self.cog.bot = MagicMock()
        self.cog.bot.user.id = 42
        self.cog.bot.fetch_guild = AsyncMock(return_value=self.guild)
        self.cog.bot.is_ready.return_value = True
        self.cog.bot.get_cog.return_value = None
        self.cog.bot.get_channel.side_effect = lambda uid: self.voice if uid == 20 else self.destination
        self.cog.bot.get_guild.return_value = self.guild
        self.cog.save = MagicMock()
        self.cog.refresh_interest_cards = AsyncMock()
        self.cog.interest_baseline = set()
        self.cog.arrivals = {}
        self.topic = store.topic(1, 'EA SPORTS FC')
        store.remember(self.topic)
        self.session = dict(id='s', started=100, qualified=100, destination=30, message=99,
                            participants={'10': 'Player 10'}, first_member=10)
        self.cog.state = dict(settings={'routes': {'40': 30}}, sessions={'20': self.session})
        store.toggle(self.topic['id'], 1, 11, 'once')
        store.toggle(self.topic['id'], 1, 12, 'always')

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def event(self, uid=10, message=99):
        result = interaction(self.people[uid], guild=self.guild, channel=self.destination)
        result.channel_id = 30
        result.message = types.SimpleNamespace(id=message)
        return result

    async def preview(self, uid=10, message=99):
        card = CardView(self.cog, '20', self.session)
        button = next(item for item in card.children if item.label == '📣 通知隊友')
        event = self.event(uid, message)
        await button.callback(event)
        card.stop()
        return event, event.followup.send.call_args.kwargs.get('view')

    async def confirm(self, view, uid=10):
        event = self.event(uid, 999)  # The private prompt has its own message id.
        await view.confirm.callback(event)
        return event

    async def test_poll_render_edit_and_retry_never_reserve_or_ping(self):
        before = store.preferences(self.topic['id'])
        await self.cog.notify_interested(self.voice, self.session)
        await self.cog._notify_interested_locked(self.voice, self.session, retry_batch=0)
        await self.cog.render(self.voice, self.session)
        await self.cog.reconcile()
        self.assertEqual(store.preferences(self.topic['id']), before)
        self.assertEqual(store.unreserved_members('s', self.topic['id']), [11, 12])
        self.destination.send.assert_not_awaited()
        self.assertEqual(self.message.edit.call_args.kwargs['allowed_mentions'].to_dict(), {'parse': []})

    async def test_first_card_keeps_threshold_and_is_completely_silent(self):
        self.cog.state['sessions'] = {}
        with patch('cogs.squad_cards.time.time', return_value=100):
            await self.cog.reconcile()
        with patch('cogs.squad_cards.time.time', return_value=129):
            await self.cog.reconcile()
        self.destination.send.assert_not_awaited()
        with patch('cogs.squad_cards.time.time', return_value=130):
            await self.cog.reconcile()
        self.destination.send.assert_awaited_once()
        kwargs = self.destination.send.call_args.kwargs
        self.assertNotIn('content', kwargs)
        self.assertTrue(kwargs['silent'])
        self.assertEqual(kwargs['allowed_mentions'].to_dict(), {'parse': []})
        self.assertIn('📣 通知隊友', [item.label for item in kwargs['view'].children])
        self.assertEqual(store.preferences(self.topic['id']), {11: 'once', 12: 'always'})

    async def test_preview_is_private_read_only_then_owner_confirms_once(self):
        event, view = await self.preview()
        self.assertIn('2 位', event.followup.send.call_args.args[0])
        self.assertTrue(event.followup.send.call_args.kwargs['ephemeral'])
        self.assertEqual(event.followup.send.call_args.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        self.assertEqual(store.preferences(self.topic['id']), {11: 'once', 12: 'always'})
        self.destination.send.assert_not_awaited()
        await asyncio.gather(self.confirm(view), self.confirm(view))
        self.destination.send.assert_awaited_once()
        kwargs = self.destination.send.call_args.kwargs
        self.assertEqual(kwargs['allowed_mentions'].to_dict(), {'users': [11, 12], 'parse': []})
        self.assertEqual(store.preferences(self.topic['id']), {12: 'always'})
        _, again = await self.preview()
        self.assertIsNone(again)
        await self.cog.reconcile()
        self.destination.send.assert_awaited_once()

    async def test_count_excludes_current_session_bots_present_and_permissions(self):
        store.toggle(self.topic['id'], 1, 10)
        store.toggle(self.topic['id'], 1, 13)
        store.toggle(self.topic['id'], 1, 14, excluded_session='s')
        store.toggle(self.topic['id'], 1, 15)
        self.destination.permissions_for.side_effect = lambda m: discord.Permissions(
            view_channel=m.id != 15, read_message_history=True)
        event, view = await self.preview()
        self.assertEqual(view.recipients, (11, 12))
        self.assertIn('2 位', event.followup.send.call_args.args[0])
        await self.confirm(view)
        self.assertEqual(store.preferences(self.topic['id']), {10: 'once', 12: 'always', 13: 'once', 14: 'once', 15: 'once'})

    async def test_other_user_admin_unknown_owner_and_wrong_card_denied(self):
        self.people[11].guild_permissions = discord.Permissions(administrator=True)
        _, view = await self.preview(11)
        self.assertIsNone(view)
        _, view = await self.preview(message=100)
        self.assertIsNone(view)
        tempvc_storage.forget(20)
        _, view = await self.preview()
        self.assertIsNone(view)
        self.destination.send.assert_not_awaited()
        self.assertEqual(store.preferences(self.topic['id']), {11: 'once', 12: 'always'})

    async def test_confirm_rechecks_owner_user_source_author_and_permissions(self):
        for change in ('user', 'owner', 'author', 'permission', 'card', 'session', 'end', 'timeout', 'game'):
            with self.subTest(change=change):
                _, view = await self.preview()
                self.assertIsNotNone(view)
                if change == 'owner':
                    tempvc_storage.remember(20, 1, 11)
                elif change == 'author':
                    self.message.author.id = 500
                elif change == 'permission':
                    self.voice.permissions_for.return_value = discord.Permissions.none()
                elif change == 'card':
                    self.session['message'] = 88
                elif change == 'session':
                    self.cog.state['sessions']['20'] = dict(self.session)
                elif change == 'end':
                    self.session['ended'] = 200
                elif change == 'timeout':
                    view.expires = 0
                elif change == 'game':
                    self.session['game'] = 'FC27'
                await self.confirm(view, 11 if change == 'user' else 10)
                self.destination.send.assert_not_awaited()
                self.assertEqual(store.unreserved_members('s', self.topic['id']), [11, 12])
                tempvc_storage.remember(20, 1, 10)
                self.message.author.id = 42
                self.voice.permissions_for.return_value = discord.Permissions(view_channel=True, connect=True)
                self.session['message'] = 99
                self.session.pop('ended', None)
                self.session.pop('game', None)
                self.cog.state['sessions']['20'] = self.session

    async def test_leave_rejoin_disconnect_and_changed_recipients_invalidate_preview(self):
        for change in ('leave', 'disconnect', 'new_subscription', 'cancel'):
            with self.subTest(change=change):
                _, view = await self.preview()
                if change == 'leave':
                    voice_invites.observe_voice(self.cog, self.voice, None)
                    voice_invites.observe_voice(self.cog, None, self.voice)
                elif change == 'disconnect':
                    await self.cog.on_disconnect()
                    await self.cog.on_resumed()
                elif change == 'new_subscription':
                    store.toggle(self.topic['id'], 1, 14)
                else:
                    store.toggle(self.topic['id'], 1, 12, 'always')
                await self.confirm(view)
                self.destination.send.assert_not_awaited()
                self.assertIn(11, store.preferences(self.topic['id']))
                if change == 'new_subscription':
                    store.toggle(self.topic['id'], 1, 14)
                if change == 'cancel':
                    store.toggle(self.topic['id'], 1, 12, 'always')

    async def test_restart_baseline_requires_new_intent_and_uncertain_send_never_replays(self):
        self.cog.interest_baseline = {'s'}
        await self.cog.notify_interested(self.voice, self.session)
        self.destination.send.assert_not_awaited()
        _, view = await self.preview()
        self.destination.send.side_effect = TimeoutError('unknown send')
        with self.assertLogs('cogs.squad_cards', level='ERROR'):
            result = await self.confirm(view)
        self.assertIn('結果未明', result.followup.send.call_args.args[0])
        self.destination.send.assert_awaited_once()
        self.assertEqual(store.pending_deliveries('s', self.topic['id']), [])
        _, again = await self.preview()
        self.assertIsNone(again)
        await self.cog.notify_interested(self.voice, self.session)
        await self.cog._notify_interested_locked(self.voice, self.session, retry_batch=0)
        self.destination.send.assert_awaited_once()

    async def test_owner_change_during_recipient_fetch_does_not_consume(self):
        _, view = await self.preview()
        original = self.guild.fetch_member.side_effect
        def changing(uid):
            if uid == 12:
                tempvc_storage.remember(20, 1, 11)
            return original(uid)
        self.guild.fetch_member.side_effect = changing
        await self.confirm(view)
        self.destination.send.assert_not_awaited()
        self.assertEqual(store.unreserved_members('s', self.topic['id']), [11, 12])

    def test_fc_scope_cannot_be_bypassed_by_profile_override_other_games_unchanged(self):
        self.assertTrue(requires_confirmation(self.voice, {'profile': 'other', 'game': 'Custom'}))
        other = types.SimpleNamespace(category=types.SimpleNamespace(name='Apex Legends'))
        self.assertFalse(requires_confirmation(other, {}))
        self.assertFalse(requires_confirmation(self.voice, {'plan_id': 'p'}))
        self.assertTrue(requires_confirmation(other, {'game': 'FC27'}))
        self.assertTrue(requires_confirmation(None, {'fc_notification_gate': True}))

    async def test_multiple_private_previews_and_changed_scope_cannot_notify_twice(self):
        _, first = await self.preview()
        _, second = await self.preview()
        result = await self.confirm(first)
        self.assertIn('已確認送出 2 位', result.followup.send.call_args.args[0])
        await self.confirm(second)
        self.destination.send.assert_awaited_once()
        self.session['game'] = 'FC27'
        new_topic = store.topic(1, 'FC27')
        store.remember(new_topic)
        store.toggle(new_topic['id'], 1, 14)
        event, view = await self.preview()
        self.assertIsNone(view)
        self.assertIn('0 位', event.followup.send.call_args.args[0])
        self.assertEqual(store.reserve('s', new_topic['id'], [14], session_once=True), [])
        self.assertEqual(store.preferences(new_topic['id']), {14: 'once'})
        # Other games retain the original session/game rule.
        self.assertEqual(store.reserve('s', new_topic['id'], [14]), [14])

    async def test_known_failure_has_honest_feedback_and_no_staff_or_poll_retry(self):
        _, view = await self.preview()
        self.destination.send.side_effect = discord.Forbidden(types.SimpleNamespace(status=403, reason='Forbidden'), 'denied')
        with self.assertLogs('cogs.squad_cards', level='ERROR'):
            result = await self.confirm(view)
        self.assertIn('已確認送出 0 位', result.followup.send.call_args.args[0])
        self.assertIn('處理失敗', result.followup.send.call_args.args[0])
        with patch('features.squad_interest.time.time', return_value=10**12):
            self.assertEqual(store.pending_deliveries('s', self.topic['id']), [(0, [11, 12])])
            await self.cog.notify_interested(self.voice, self.session)
            await self.cog._notify_interested_locked(self.voice, self.session, retry_batch=0)
        self.destination.send.assert_awaited_once()

    async def test_partial_batches_report_actual_success_before_owner_leaves(self):
        for uid in range(100, 121):
            self.people[uid] = member(uid, guild=self.guild)
            store.toggle(self.topic['id'], 1, uid)
        _, view = await self.preview()
        async def send(*args, **kwargs):
            voice_invites.observe_voice(self.cog, self.voice, None)
            return types.SimpleNamespace(id=501)
        self.destination.send.side_effect = send
        result = await self.confirm(view)
        self.destination.send.assert_awaited_once()
        self.assertIn('已確認送出 20 位', result.followup.send.call_args.args[0])
        self.assertIn('不會自動重發', result.followup.send.call_args.args[0])

    async def test_saved_confirmation_flag_and_inactive_private_view_are_not_intent(self):
        self.session['fc_confirmed'] = True
        _, view = await self.preview()
        await self.cog._notify_interested_locked(self.voice, self.session, fc_confirmation=view)
        await self.cog.notify_interested(self.voice, self.session)
        self.destination.send.assert_not_awaited()
        self.assertEqual(store.unreserved_members('s', self.topic['id']), [11, 12])
        view.stop()

    async def test_subscription_change_at_reservation_keeps_once_and_attempt_unused(self):
        _, view = await self.preview()
        original = store.reserve
        def changed(*args, **kwargs):
            store.toggle(self.topic['id'], 1, 12, 'always')
            return original(*args, **kwargs)
        with patch.object(store, 'reserve', side_effect=changed):
            await self.confirm(view)
        self.destination.send.assert_not_awaited()
        self.assertEqual(store.preferences(self.topic['id']), {11: 'once'})
        self.assertEqual(store.unreserved_members('s', self.topic['id']), [11])
        _, reopened = await self.preview()
        self.assertEqual(reopened.recipients, (11,))
        await self.confirm(reopened)
        self.destination.send.assert_awaited_once()

    def detached_permission_snapshots(self):
        """Model REST channels/roles as separate snapshots, not gateway objects."""
        denied = set()
        fresh_guild = MagicMock(spec=discord.Guild)
        fresh_guild.id = 1
        fresh_guild.fetch_member = AsyncMock(side_effect=lambda uid: self.people.get(uid))
        def channel_snapshot(uid):
            result = MagicMock(spec=discord.VoiceChannel if uid == 20 else discord.TextChannel)
            result.id, result.guild = uid, fresh_guild
            snapshot = set(denied)
            result.permissions_for.side_effect = lambda m: discord.Permissions(
                view_channel=True, read_message_history=True, connect=m.id not in snapshot)
            result.fetch_message = AsyncMock(return_value=self.message)
            return result
        fresh_guild.fetch_channel = AsyncMock(side_effect=channel_snapshot)
        self.cog.bot.fetch_guild.return_value = fresh_guild
        return denied, fresh_guild

    async def test_owner_connect_revoked_during_recipient_fetch_preserves_once(self):
        self.detached_permission_snapshots()
        _, view = await self.preview()
        def revoke(uid):
            if uid == 12:
                self.voice.permissions_for.side_effect = lambda m: discord.Permissions(
                    view_channel=True, connect=m.id != 10)
            return self.people.get(uid)
        self.guild.fetch_member.side_effect = revoke
        result = await self.confirm(view)
        self.destination.send.assert_not_awaited()
        self.assertEqual(store.unreserved_members('s', self.topic['id']), [11, 12])
        self.assertIn('未確認送出', result.followup.send.call_args.args[0])

    async def test_cached_recipient_deny_wins_over_independent_rest_allow(self):
        self.detached_permission_snapshots()
        _, view = await self.preview()
        def revoke(uid):
            # User 11 was already fetched. The later await exposes the revocation.
            if uid == 12:
                self.voice.permissions_for.side_effect = lambda m: discord.Permissions(
                    view_channel=True, connect=m.id != 11)
            return self.people.get(uid)
        self.guild.fetch_member.side_effect = revoke
        result = await self.confirm(view)
        self.destination.send.assert_not_awaited()
        self.assertEqual(store.unreserved_members('s', self.topic['id']), [11, 12])
        self.assertIn('未確認送出', result.followup.send.call_args.args[0])

    async def test_rest_role_or_overwrite_revocation_wins_over_cached_allow(self):
        denied, _ = self.detached_permission_snapshots()
        _, view = await self.preview()
        def revoke(uid):
            if uid == 12:
                denied.add(11)
            return self.people.get(uid)
        self.guild.fetch_member.side_effect = revoke
        result = await self.confirm(view)
        self.destination.send.assert_not_awaited()
        self.assertEqual(store.unreserved_members('s', self.topic['id']), [11, 12])
        self.assertIn('未確認送出', result.followup.send.call_args.args[0])
        self.assertEqual(self.cog.bot.fetch_guild.await_count, 3)  # preview, confirm, reserve

    async def test_owner_permission_revoke_during_batch_await_stops_send(self):
        self.detached_permission_snapshots()
        _, view = await self.preview()
        calls = 0
        def revoke(uid):
            nonlocal calls
            if uid == 12:
                calls += 1
                if calls == 2:  # After reservation, during this batch's member checks.
                    self.voice.permissions_for.side_effect = lambda m: discord.Permissions(
                        view_channel=True, connect=m.id != 10)
            return self.people.get(uid)
        self.guild.fetch_member.side_effect = revoke
        result = await self.confirm(view)
        self.destination.send.assert_not_awaited()
        self.assertIn('已確認送出 0 位', result.followup.send.call_args.args[0])
        self.assertIn('不會自動重發', result.followup.send.call_args.args[0])
        # Existing journal semantics: reservation occurred, but send did not.
        self.assertEqual(store.preferences(self.topic['id']), {12: 'always'})

    async def test_recipient_permission_revoke_during_batch_await_stops_send(self):
        denied, _ = self.detached_permission_snapshots()
        _, view = await self.preview()
        calls = 0
        def revoke(uid):
            nonlocal calls
            if uid == 12:
                calls += 1
                if calls == 2:
                    denied.add(11)  # Only the next REST snapshot sees the new denial.
            return self.people.get(uid)
        self.guild.fetch_member.side_effect = revoke
        result = await self.confirm(view)
        self.destination.send.assert_not_awaited()
        self.assertIn('已確認送出 0 位', result.followup.send.call_args.args[0])
        self.assertEqual(self.cog.bot.fetch_guild.await_count, 4)

    async def test_permission_refresh_is_per_batch_not_per_recipient(self):
        self.detached_permission_snapshots()
        for uid in range(100, 121):
            self.people[uid] = member(uid, guild=self.guild)
            store.toggle(self.topic['id'], 1, uid)
        _, view = await self.preview()
        result = await self.confirm(view)
        self.assertEqual(self.destination.send.await_count, 2)
        self.assertIn('已確認送出 23 位', result.followup.send.call_args.args[0])
        self.assertEqual(self.cog.bot.fetch_guild.await_count, 5)  # preview, confirm, reserve, two batches
