"""Exercise the join listener, durable queue and Discord delivery boundary offline."""
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace as N
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

import discord

import config
from cogs.welcome_log import WelcomeLog
from features import welcome_reminders as q, welcome_verification as verify


class ReminderTests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'stats.sqlite3'
        self.enterContext(patch.object(q, 'STATS_DB', self.path))
        self.enterContext(patch.object(verify, 'STATS_DB', self.path))
        self.joined = datetime(2026, 12, 31, 23, 59, 59, 123456, tzinfo=timezone(timedelta(hours=8)))
        self.now = self.joined
        self.enterContext(patch.object(q, '_utcnow', side_effect=lambda: self.now))
        self.channel = Mock(spec=discord.TextChannel, id=config.WELCOME_CHANNEL_ID, send=AsyncMock())
        self.guild = N(id=config.GUILD_ID, get_channel=lambda i: self.channel if i == self.channel.id else None,
                       name='Guild')
        self.channel.guild = self.guild
        self.member = N(id=12, guild=self.guild, joined_at=self.joined, bot=False, mention='<@12>')
        self.guild.fetch_member = AsyncMock(return_value=self.member)
        self.entry = N(verification=verify.WelcomeVerification())
        self.bot = N(get_cog=lambda name: self.entry if name == 'MemberEntry' else None,
                     user=N(mention='<@14>'), is_ready=lambda: True, wait_until_ready=AsyncMock())
        self.sent = N(id=333, channel=self.channel)
        self.welcome = self.enterContext(patch('cogs.welcome_log._send_welcome', return_value=self.sent))
        self.cog = WelcomeLog(self.bot)
        self.prepare = self.enterContext(patch.object(q, 'prepare_reminder',
                                                      return_value=(self.channel, '<@12>', 'view')))

        # A successful stub must explicitly model a confirmed HTTP trace.
        # Real response validation is exercised by the loopback SDK tests.
        from features.welcome_transport import _active

        async def acknowledged(*args, **kwargs):
            _active.get().confirmed = True

        self.channel.send.side_effect = acknowledged

    def rows(self):
        with q.connect_sqlite(self.path) as db:
            return db.execute('SELECT member, message, state FROM welcome_reminder ORDER BY joined').fetchall()

    async def join(self):
        await self.cog.on_member_join(self.member)

    async def test_event_only_join_exact_deadline_replay_and_restart(self):
        worker = self.cog.reminders
        self.assertIsNone(await worker.process_next())
        self.assertFalse(self.path.exists())
        await self.join()
        self.sent.id = 444
        await self.join()
        self.assertEqual(self.rows(), [(12, 333, 'waiting')])
        self.now += timedelta(hours=23, minutes=59)
        self.assertEqual(await worker.process_next(), 60)
        self.prepare.assert_not_awaited()
        self.now += timedelta(minutes=1)
        await asyncio.gather(*(WelcomeLog(self.bot).reminders.process_next() for _ in range(6)))
        self.prepare.assert_awaited_once_with(self.bot, 12, self.joined, 333)
        self.channel.send.assert_awaited_once()
        kw = self.channel.send.await_args.kwargs
        self.assertEqual(kw['allowed_mentions'].to_dict(), {'parse': [], 'users': [12]})
        self.assertEqual(kw['nonce'], 'c9wr:333')
        self.assertNotIn('reference', kw)
        self.assertFalse(kw.get('silent'))
        self.assertEqual(self.rows(), [(12, 333, 'sent')])
        self.assertIsNone(await worker.process_next())

    async def test_no_historical_member_or_uncertain_welcome(self):
        self.now += timedelta(days=2)
        await self.join()
        self.now = self.joined
        self.member.bot = True
        await self.join()
        self.member.bot = False
        self.guild.fetch_member.return_value = N(**(vars(self.member) | {'joined_at': self.joined + timedelta(seconds=1)}))
        await self.join()
        self.guild.fetch_member.return_value = self.member
        self.welcome.side_effect = TimeoutError
        with self.assertLogs('con9sole-bartender.welcome', level='ERROR'):
            await self.join()
        self.assertFalse(self.path.exists())

    async def test_rejoin_gets_distinct_record_old_join_cannot_rearm(self):
        await self.join()
        self.now += timedelta(hours=1)
        self.member.joined_at = self.now
        self.sent.id = 444
        await self.join()
        self.prepare.side_effect = [None, (self.channel, '<@12>', 'view')]
        self.now += q.DELAY
        await self.cog.reminders.process_next()
        await self.cog.reminders.process_next()
        self.assertEqual(self.rows(), [(12, 333, 'skipped'), (12, 444, 'sent')])
        self.channel.send.assert_awaited_once()

    async def test_durable_hold_placed_just_before_reservation(self):
        await self.join()
        self.now += q.DELAY

        async def final_check(*args):
            self.assertTrue(self.entry.verification.locks[12].locked())
            self.assertTrue(verify.remember(12))
            return self.channel, '<@12>', 'view'

        self.prepare.side_effect = final_check
        await self.cog.reminders.process_next()
        self.assertEqual(self.rows(), [(12, 333, 'skipped')])
        self.channel.send.assert_not_awaited()

    async def test_success_without_trace_is_unconfirmed_and_not_replayed(self):
        await self.join()
        self.now += q.DELAY
        self.channel.send.side_effect = None
        self.channel.send.return_value = self.sent
        with self.assertLogs(q.log, level='WARNING'):
            await self.cog.reminders.process_next()
        self.assertEqual(self.rows(), [(12, 333, 'needs_review')])
        self.assertIsNone(await WelcomeLog(self.bot).reminders.process_next())
        self.channel.send.assert_awaited_once()

    async def test_failed_delivery_is_not_replayed(self):
        await self.join()
        self.now += q.DELAY
        self.channel.send.side_effect = TimeoutError
        with self.assertLogs(q.log, level='WARNING'):
            await self.cog.reminders.process_next()
        self.assertEqual(self.rows(), [(12, 333, 'needs_review')])
        self.assertIsNone(await WelcomeLog(self.bot).reminders.process_next())
        self.channel.send.assert_awaited_once()

    async def test_crash_between_reservation_and_ack(self):
        await self.join()
        self.now += q.DELAY
        self.channel.send.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.cog.reminders.process_next()
        self.assertEqual(self.rows(), [(12, 333, 'reserved')])
        self.assertIsNone(await WelcomeLog(self.bot).reminders.process_next())
        self.channel.send.assert_awaited_once()

    async def test_worker_wakes_from_empty_and_stops_on_unload(self):
        worker = self.cog.reminders
        self.bot.tree = Mock()
        await self.cog.cog_load()
        self.addAsyncCleanup(worker.stop)
        first = worker.worker
        worker.start()
        self.assertIs(worker.worker, first)
        async with asyncio.timeout(3):
            while not self.bot.wait_until_ready.await_count:
                await asyncio.sleep(0.01)
            await self.join()
            self.now += q.DELAY
            worker.changed.set()
            while self.rows()[0][2] != 'sent':
                await asyncio.sleep(0.01)
        await self.cog.cog_unload()
        self.assertTrue(first.done())
        self.channel.send.assert_awaited_once()

    async def test_join_in_flight_at_reload_wakes_the_new_idle_worker(self):
        self.bot.tree = Mock()
        await self.cog.cog_load()
        self.addAsyncCleanup(self.cog.reminders.stop)
        sending, finish, idle = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def pending_send(*args):
            sending.set()
            await finish.wait()
            return self.sent

        self.welcome.side_effect = pending_send
        async with asyncio.timeout(3):
            join = asyncio.create_task(self.join())
            await sending.wait()
            await self.cog.cog_unload()
            new = WelcomeLog(self.bot)
            worker = new.reminders
            self.bot.get_cog = {'MemberEntry': self.entry, 'WelcomeLog': new}.get
            wait = worker.changed.wait

            async def waiting():
                idle.set()
                return await wait()

            worker.changed.wait = waiting
            await new.cog_load()
            self.addAsyncCleanup(new.cog_unload)
            await idle.wait()
            finish.set()
            await join
            self.now += q.DELAY
            while self.rows()[0][2] != 'sent':
                await asyncio.sleep(0.01)
        self.channel.send.assert_awaited_once()

    async def test_disconnect_during_reservation(self):
        await self.join()
        self.now += q.DELAY
        self.bot.is_ready = Mock(side_effect=[True, False])
        await self.cog.reminders.process_next()
        self.channel.send.assert_not_awaited()
        self.assertEqual(self.rows(), [(12, 333, 'skipped')])

    async def test_wrong_destination(self):
        await self.join()
        self.now += q.DELAY
        self.channel.id = 111
        await self.cog.reminders.process_next()
        self.channel.send.assert_not_awaited()
        self.assertEqual(self.rows(), [(12, 333, 'skipped')])


class ReminderDeliveryTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from tests import test_welcome_reminder_card as card
        await card.ReminderCardTests.asyncSetUp(self)
        self.enterContext(patch.object(q, 'STATS_DB', verify.STATS_DB))
        self.bot.is_ready = lambda: True
        self.bot.user.mention = f'<@{card.BOT}>'
        self.guild_obj = await self.bot.fetch_guild(card.GUILD)
        channel = await self.guild_obj.fetch_channel(card.WELCOME)
        self.enterContext(patch.object(discord.Guild, 'get_channel',
                                       lambda g, cid: channel if cid == card.WELCOME else None))
        self.client._connection.allowed_mentions = discord.AllowedMentions.all()
        self.http.send_message.return_value = self.cards[card.ORIGINAL]
        self.joiner = await self.guild_obj.fetch_member(card.NEW)
        self.welcome = WelcomeLog(self.bot)
        self.cogs['WelcomeLog'] = self.welcome
        await self.welcome.on_member_join(self.joiner)
        self.http.send_message.assert_awaited_once()
        self.assertEqual(self.http.send_message.await_args.kwargs['params'].payload['allowed_mentions'], {'parse': []})
        self.http.send_message.reset_mock()
        self.enterContext(patch.object(q, '_utcnow', return_value=self.joiner.joined_at + q.DELAY))

    async def assert_skipped_once(self):
        await self.welcome.reminders.process_next()
        self.assertIsNone(await WelcomeLog(self.bot).reminders.process_next())
        self.http.send_message.assert_not_awaited()
        with q.connect_sqlite(q.STATS_DB) as db:
            self.assertEqual(db.execute('SELECT state FROM welcome_reminder').fetchall(), [('skipped',)])

    async def test_missing_channel_overwrites_skips(self):
        del self.channel['permission_overwrites']
        await self.assert_skipped_once()

    async def test_missing_member_role_permissions_skips(self):
        del self.roles[1]['permissions']
        await self.assert_skipped_once()

    async def test_missing_verified_position_skips(self):
        del self.roles[3]['position']
        await self.assert_skipped_once()

    async def test_actual_sdk_payload_after_restart(self):
        from tests.test_welcome_reminder_card import REMINDER
        await self.cogs['MemberEntry'].cog_load()
        self.http.send_message.return_value = dict(self.http.send_message.return_value, id=str(REMINDER))
        before = len(self.client.persistent_views)
        self.http.get_guild.reset_mock()
        self.http.get_channel.reset_mock()
        await WelcomeLog(self.bot).reminders.process_next()
        self.http.get_guild.assert_awaited_once_with(config.GUILD_ID, with_counts=False)
        self.http.get_channel.assert_awaited_once_with(config.WELCOME_CHANNEL_ID)
        self.http.send_message.assert_awaited_once()
        self.assertEqual(self.http.send_message.await_args.args, (config.WELCOME_CHANNEL_ID,))
        data = self.http.send_message.await_args.kwargs['params'].payload
        self.assertEqual(data['allowed_mentions'], {'parse': [], 'users': [self.joiner.id]})
        self.assertNotIn('message_reference', data)
        self.assertTrue(data['enforce_nonce'])
        self.assertIn('打開歡迎卡', data['content'])
        self.assertEqual([b['label'] for r in data['components'] for b in r['components']],
                         ['我是人類', '邀請朋友', '聯絡 Helper'])
        self.assertEqual(len(self.client.persistent_views), before)
        handlers = self.client._connection._view_store._views[None]
        for row in data['components']:
            for button in row['components']:
                self.assertIn((button['type'], button['custom_id']), handlers)
        self.http.create_invite.assert_not_awaited()
        self.http.add_role.assert_not_awaited()

    async def test_existing_grant_revocation_or_review_blocks_without_role(self):
        verify.remember(self.joiner.id)
        self.http.get_member.reset_mock()
        await self.welcome.reminders.process_next()
        self.http.send_message.assert_not_awaited()

        self.http.get_member.assert_not_awaited()

    async def test_verified_at_deadline_skips(self):
        self.members[self.joiner.id]['roles'].append(str(config.VERIFIED_ROLE_ID))
        await self.welcome.reminders.process_next()
        self.http.send_message.assert_not_awaited()
