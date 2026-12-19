"""Independent voice timer interleaving regressions; no Discord connection."""
import asyncio
import itertools
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from core.sqlite_storage import connect_sqlite

import cogs.community_levels as levels
from features.community_levels import Ledger


class VoiceRaceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.guild_patch = patch.object(levels.config, 'GUILD_ID', 1)
        self.guild_patch.start()
        self.bot = MagicMock()
        self.bot.is_ready.return_value = True
        self.cog = levels.CommunityLevels(self.bot)
        self.cog.ledger = Ledger(Path(self.tmp.name) / 'voice.sqlite3')
        self.cog.cfg = self.cog.ledger.configure(1, mode='preview')
        self.cog.gateway_confirmed = True
        self.guild = types.SimpleNamespace(id=1, afk_channel=None,
            voice_channels=[], stage_channels=[])
        self.channel = self.make_channel(30)
        self.guild.voice_channels = [self.channel]
        self.a, self.b = self.make_member(10), self.make_member(11)
        self.channel.members = [self.a, self.b]
        self.bot.get_guild.return_value = self.guild
        self.cog.reconcile_voice_members(self.channel, 0)

    async def asyncTearDown(self):
        self.guild_patch.stop()
        self.tmp.cleanup()

    def make_channel(self, uid):
        return types.SimpleNamespace(id=uid, guild=self.guild, members=[],
            parent_id=None, category_id=None)

    def make_member(self, uid, channel=None):
        channel = channel or self.channel
        voice = types.SimpleNamespace(channel=channel, self_deaf=False,
            deaf=False, afk=False, suppress=False, self_mute=False, mute=False)
        return types.SimpleNamespace(id=uid, guild=self.guild, bot=False,
            roles=[], voice=voice, premium_since=None)

    def voice_xp(self, uid):
        return self.cog.ledger.profile(1, uid)['voice']

    async def run_interleaving(self, transition):
        original = self.cog.credit
        triggered = False
        async def wrapped(member, channel, source, event, now=None):
            nonlocal triggered
            result = await original(member, channel, source, event, now)
            if not triggered:
                triggered = True
                await transition()
            return result
        self.cog.credit = wrapped
        with patch.object(levels.time, 'monotonic', return_value=1000):
            await levels.CommunityLevels.voice_tick.coro(self.cog)
        self.assertTrue(triggered)
        self.cog.credit = original

    async def test_peer_leaves_during_first_award_no_invalid_second_or_resurrection(self):
        async def leave():
            before = self.b.voice
            self.channel.members.remove(self.b)
            self.b.voice = None
            await self.cog.on_voice_state_update(self.b, before,
                types.SimpleNamespace(channel=None))
        await self.run_interleaving(leave)
        self.assertEqual(self.voice_xp(10), 25)
        self.assertEqual(self.voice_xp(11), 0)
        self.assertEqual(self.cog.voice_clock, {})
        # A subsequent healthy interval is still processed; the loop has not died.
        self.b = self.make_member(11)
        self.channel.members.append(self.b)
        with patch.object(levels.time, 'monotonic', return_value=1100):
            await levels.CommunityLevels.voice_tick.coro(self.cog)
        with patch.object(levels.time, 'monotonic', return_value=1401), patch.object(levels.time, 'time', return_value=2000000000):
            await levels.CommunityLevels.voice_tick.coro(self.cog)
        self.assertEqual(self.voice_xp(10), 50)
        self.assertEqual(self.voice_xp(11), 25)

    async def test_peer_deafens_during_first_award_no_invalid_second(self):
        async def deafen():
            before = types.SimpleNamespace(channel=self.channel)
            self.b.voice.self_deaf = True
            await self.cog.on_voice_state_update(self.b, before, self.b.voice)
        await self.run_interleaving(deafen)
        self.assertEqual(self.voice_xp(10), 25)
        self.assertEqual(self.voice_xp(11), 0)
        self.assertEqual(self.cog.voice_clock, {})

    async def test_disconnect_during_first_award_keeps_clocks_empty(self):
        async def disconnect():
            await self.cog.on_disconnect()
            self.bot.is_ready.return_value = False
        await self.run_interleaving(disconnect)
        self.assertEqual(self.voice_xp(10), 25)
        self.assertEqual(self.voice_xp(11), 0)
        self.assertEqual(self.cog.voice_clock, {})
        with patch.object(levels.time, 'monotonic', return_value=5000):
            await levels.CommunityLevels.voice_tick.coro(self.cog)
        self.assertEqual(self.voice_xp(11), 0)

    async def test_disconnect_while_waiting_for_ledger_lock_cannot_award(self):
        await self.cog.lock.acquire()
        pending = asyncio.create_task(self.cog.credit(self.a, self.channel,
            'voice', 'waiting-at-disconnect', 2000000000))
        await asyncio.sleep(0)
        await self.cog.on_disconnect()
        self.bot.is_ready.return_value = False
        self.cog.lock.release()
        await pending
        self.assertEqual(self.voice_xp(10), 0)
        self.assertIsNone(self.cog.ledger.event_proof(1, 'waiting-at-disconnect'))

    async def test_new_listener_clock_in_previously_scanned_channel_is_preserved(self):
        earlier = self.make_channel(20)
        self.guild.voice_channels.insert(0, earlier)
        c, d = self.make_member(12, earlier), self.make_member(13, earlier)
        async def join():
            earlier.members = [c, d]
            await self.cog.on_voice_state_update(c,
                types.SimpleNamespace(channel=None), c.voice)
        await self.run_interleaving(join)
        self.assertEqual(self.cog.voice_clock.get((20, 12)), 1000)
        self.assertEqual(self.cog.voice_clock.get((20, 13)), 1000)
        self.assertEqual(self.voice_xp(12), 0)
        self.assertEqual(self.voice_xp(13), 0)

    def clock(self, seconds):
        return patch.object(levels, 'time', types.SimpleNamespace(
            monotonic=lambda: seconds, time=lambda: 2_000_000_000 + seconds))

    async def voice_change(self, seconds, member, **changes):
        before = types.SimpleNamespace(**vars(member.voice))
        vars(member.voice).update(changes)
        with self.clock(seconds):
            await self.cog.on_voice_state_update(member, before, member.voice)

    async def tick(self, seconds):
        with self.clock(seconds):
            await levels.CommunityLevels.voice_tick.coro(self.cog)

    async def test_solo_share_starts_only_on_explicit_stream_stops_without_backfill(self):
        self.channel.members = [self.a]
        await self.tick(0)
        await self.voice_change(10, self.a, self_video=True, self_stream=1)
        await self.tick(310)
        self.assertFalse(self.cog.voice_clock)
        await self.voice_change(320, self.a, self_stream=True)
        await self.tick(619)
        self.assertEqual(self.voice_xp(10), 0)
        await self.tick(620)
        await self.tick(620)
        self.assertEqual(self.voice_xp(10), 26)
        self.assertEqual(self.cog.ledger.daily_task_count(1, 10, 'voice', 2_000_000_620), 0)
        await self.voice_change(910, self.a, self_stream=False)
        self.assertFalse(self.cog.voice_clock)
        self.assertFalse(self.cog.share_windows)
        await self.tick(1300)
        self.assertEqual(self.voice_xp(10), 26)

    async def test_solo_then_peer_joins_leaves_and_returns_only_full_pair_counts_for_task(self):
        self.cog.cfg = self.cog.ledger.configure(1, mode='active')
        self.cog.repair_pending = AsyncMock()
        self.cog.apply_rewards = AsyncMock()
        self.cog.task_credit = AsyncMock()
        self.channel.members = [self.a]
        self.b.voice.channel = None
        await self.voice_change(0, self.a, self_stream=True)
        task = types.SimpleNamespace(key='voice')
        with patch('features.daily_bar.get_daily_bar_task', return_value=task):
            await self.tick(300)
            self.channel.members.append(self.b)
            await self.voice_change(310, self.b, channel=self.channel)
            self.channel.members.remove(self.b)
            await self.voice_change(580, self.b, channel=None)
            self.channel.members.append(self.b)
            await self.voice_change(599, self.b, channel=self.channel)
            await self.tick(600)
            self.assertEqual((self.voice_xp(10), self.voice_xp(11)), (52, 0))
            self.cog.task_credit.assert_not_awaited()
            ledger = Ledger(self.cog.ledger.path)
            self.assertEqual(ledger.daily_task_count(1, 10, 'voice', 2_000_000_600), 0)
            await self.tick(900)
            await self.tick(900)
            self.assertEqual((self.voice_xp(10), self.voice_xp(11)), (78, 25))
            self.assertEqual(ledger.daily_task_count(1, 10, 'voice', 2_000_000_900), 1)
            self.assertEqual([call.args[0].user.id for call in self.cog.task_credit.await_args_list], [10, 11])

    async def test_later_teammate_completes_both_tasks_without_extra_voice_credit(self):
        await self.check_later_teammate()

    async def test_missing_first_pair_completion_is_retried_without_double_credit(self):
        from features.daily_bar import complete_daily_bar_task
        attempts = []

        def fail_first_write(**kwargs):
            if kwargs['user_id'] == self.a.id:
                attempts.append(kwargs['now'])
                if len(attempts) == 1:
                    return False
            return complete_daily_bar_task(**kwargs)

        with patch('features.daily_bar.complete_daily_bar_task', side_effect=fail_first_write):
            await self.check_later_teammate()
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])

    async def check_later_teammate(self):
        self.cog.cfg = self.cog.ledger.configure(1, mode='active')
        self.cog.repair_pending = AsyncMock()
        self.cog.apply_rewards = AsyncMock()
        self.channel.members = [self.a]
        self.b.voice.channel = None
        task = types.SimpleNamespace(key='voice', target=1)
        interaction = types.SimpleNamespace(user=self.a, guild_id=1, channel=self.channel)
        with (patch('features.daily_bar.get_daily_bar_task', return_value=task),
              patch('features.daily_bar.STATS_DB', Path(self.tmp.name) / 'daily.sqlite3')):
            await self.voice_change(0, self.a, self_stream=True)
            self.channel.members.append(self.b)
            await self.voice_change(60, self.b, channel=self.channel)
            for second in range(90, 360, 30):
                await self.tick(second)
            self.assertEqual((self.voice_xp(10), self.voice_xp(11)), (26, 0))
            self.assertEqual(self.cog.ledger.profile(1, 10)['total'], 26)
            await self.tick(360)
            await self.tick(360)
            self.channel.members.remove(self.b)
            await self.voice_change(370, self.b, channel=None)
            await self.tick(600)
            self.cog.ledger = Ledger(self.cog.ledger.path)
            for user, voice in ((self.a, 52), (self.b, 25)):
                interaction.user = user
                status = await self.cog.daily_task_status(interaction, now=2_000_000_601)
                self.assertEqual(status['progress'], 1)
                self.assertIsNone(await self.cog.task_credit(interaction, now=2_000_000_601))
                self.assertEqual(self.voice_xp(user.id), voice)
                self.assertEqual(self.cog.ledger.profile(1, user.id)['total'], voice + 5)

    async def test_reopening_daily_task_after_solo_award_cannot_grant_teammate_bonus(self):
        self.cog.cfg = self.cog.ledger.configure(1, mode='active')
        self.cog.repair_pending = AsyncMock()
        self.cog.apply_rewards = AsyncMock()
        self.channel.members = [self.a]
        interaction = types.SimpleNamespace(user=self.a, guild_id=1, channel=self.channel)
        task = types.SimpleNamespace(key='voice', target=1)
        with (patch('features.daily_bar.get_daily_bar_task', return_value=task),
              patch('features.daily_bar.get_daily_bar_completion', return_value=None),
              patch('features.daily_bar.complete_daily_bar_task') as complete):
            await self.voice_change(0, self.a, self_stream=True)
            await self.tick(300)
            self.cog.ledger = Ledger(self.cog.ledger.path)
            now = 2_000_000_301
            status = await self.cog.daily_task_status(interaction, now=now)
            self.assertEqual(status['progress'], 0)
            self.assertIsNone(await self.cog.task_credit(interaction, now=now))
            complete.assert_not_called()
            self.assertEqual(self.cog.ledger.profile(1, 10)['total'], 26)

    async def test_solo_stop_between_ticks_settles_only_completed_share_segments(self):
        self.channel.members = [self.a]
        await self.voice_change(0, self.a, self_stream=True)
        await self.voice_change(301, self.a, self_stream=False)
        await self.voice_change(302, self.a, self_stream=False)
        await self.tick(330)
        self.assertEqual(self.voice_xp(10), 1)
        self.assertFalse(self.cog.voice_clock)
        self.assertFalse(self.cog.share_windows)

    async def test_solo_clock_replaced_while_waiting_for_ledger_lock(self):
        self.channel.members = [self.a]
        self.cog.cfg = self.cog.ledger.configure(1, voice_interval=60)
        await self.voice_change(0, self.a, self_stream=True)
        async with self.cog.lock:
            pending = asyncio.create_task(self.tick(60))
            await asyncio.sleep(0)
            self.assertFalse(pending.done())
            await self.voice_change(61, self.a, self_stream=False)
            await self.voice_change(62, self.a, self_stream=True)
        await pending
        self.assertEqual(self.voice_xp(10), 0)
        self.assertEqual(self.cog.voice_clock[(30, 10)], 62)
        await self.tick(122)
        self.assertEqual(self.voice_xp(10), 25)

    async def test_solo_move_disconnect_and_reconfirmed_share_start_fresh(self):
        self.channel.members = [self.a]
        await self.voice_change(0, self.a, self_stream=True)
        other = self.make_channel(31)
        self.guild.voice_channels.append(other)
        self.channel.members, other.members = [], [self.a]
        await self.voice_change(299, self.a, channel=other)
        await self.tick(598)
        await self.cog.on_disconnect()
        self.cog.reconcile_memberships = AsyncMock()
        self.cog.reconcile_sources = AsyncMock()
        await self.cog.on_ready()
        await self.tick(1200)
        await self.tick(1499)
        self.assertEqual(self.voice_xp(10), 0)
        await self.tick(1500)
        self.assertEqual(self.voice_xp(10), 26)

    async def test_solo_stream_cannot_bypass_voice_exclusions(self):
        self.channel.members = [self.a]
        self.cog.cfg = self.cog.ledger.configure(1, excluded_roles=[99], excluded_channels=[31])
        await self.voice_change(0, self.a, self_stream=True)
        for flag in ('self_deaf', 'deaf', 'afk', 'suppress'):
            await self.voice_change(1, self.a, **{flag: True})
            self.assertFalse(self.cog.voice_clock)
            self.assertFalse(self.cog.share_windows)
            await self.voice_change(1, self.a, **{flag: False})
        self.a.roles = [types.SimpleNamespace(id=99)]
        await self.tick(310)
        self.a.roles = []
        self.channel.category_id = 31
        await self.tick(620)
        self.channel.category_id = None
        self.a.bot = True
        await self.tick(930)
        self.assertEqual(self.voice_xp(10), 0)
        self.assertFalse(self.cog.voice_clock)

    async def test_mid_interval_streaming_independent_of_voice_and_tasks(self):
        await self.voice_change(120, self.a, self_stream=True)
        await self.voice_change(140, self.b, self_video=True)
        await self.tick(300)
        self.assertEqual((self.voice_xp(10), self.voice_xp(11)), (25, 25))
        await self.tick(419.99)
        self.assertEqual(self.voice_xp(10), 25)
        await self.tick(420)
        await self.tick(420)
        self.assertEqual((self.voice_xp(10), self.voice_xp(11)), (26, 25))
        await self.tick(600)
        self.assertEqual(self.voice_xp(10), 51)
        await self.tick(720)
        self.assertEqual((self.voice_xp(10), self.voice_xp(11)), (52, 50))
        self.assertEqual(self.cog.ledger.daily_task_count(1, 10, 'voice', 2_000_000_720), 2)

    async def test_stop_between_ticks_pays_full_segments_and_discards_remainder(self):
        await self.voice_change(0, self.a, self_stream=True)
        await self.voice_change(299, self.a, self_stream=False)
        await self.voice_change(300, self.a, self_stream=True)
        await self.voice_change(302, self.a, self_mute=True)
        await self.voice_change(599, self.a, self_stream=True)
        self.assertEqual(self.voice_xp(10), 0)
        await self.voice_change(601, self.a, self_stream=False)
        await self.voice_change(602, self.a, self_stream=False)
        self.assertEqual(self.voice_xp(10), 1)
        self.assertEqual(self.cog.voice_clock[(30, 10)], 0)
        self.assertFalse(self.cog.share_windows)

    async def test_both_share_late_tick_no_drift_or_multiplier(self):
        self.cog.cfg = self.cog.ledger.configure(1, voice_interval=3600, voice_xp=40)
        self.a.premium_since = True
        for m in (self.a, self.b):
            await self.voice_change(0, m, self_stream=True)
        await self.tick(329)
        await self.tick(600)
        self.assertEqual((self.voice_xp(10), self.voice_xp(11)), (2, 2))

    async def test_loss_of_peer_disconnect_and_afk_clear_only_unfinished_time(self):
        await self.voice_change(0, self.a, self_stream=True)
        await self.voice_change(290, self.b, self_deaf=True)
        self.assertEqual(self.cog.share_windows[(30, 10)].start, 0)
        await self.tick(300)
        self.assertEqual(self.voice_xp(10), 26)
        await self.voice_change(310, self.b, self_deaf=False)
        await self.tick(599)
        await self.cog.on_disconnect()
        self.assertFalse(self.cog.share_windows)
        self.cog.gateway_confirmed = True
        await self.tick(610)
        self.guild.afk_channel = self.channel
        await self.tick(920)
        self.assertEqual(self.voice_xp(10), 26)
        self.assertFalse(self.cog.share_windows)

    async def test_move_and_ineligible_states_cannot_carry_partial_sharing(self):
        await self.voice_change(0, self.a, self_stream=True)
        new = self.make_channel(31)
        self.guild.voice_channels.append(new)
        self.channel.members.remove(self.a)
        new.members = [self.a, self.make_member(12, new)]
        await self.voice_change(299, self.a, channel=new)
        await self.tick(301)
        self.assertNotIn((30, 10), self.cog.share_windows)
        self.assertEqual(self.cog.share_windows[(31, 10)].start, 299)
        await self.voice_change(590, self.a, suppress=True)
        await self.tick(700)
        self.assertEqual(self.voice_xp(10), 0)

    async def test_active_bonus_persists_once_and_enqueues_role_without_task(self):
        self.cog.cfg = self.cog.ledger.configure(1, mode='active', voice_interval=600)
        self.cog.apply_rewards = AsyncMock()
        self.cog.task_credit = AsyncMock()
        await self.voice_change(0, self.a, self_stream=True)
        session = self.cog.share_windows[(30, 10)].session
        await self.tick(300)
        self.cog.apply_rewards.assert_awaited_once_with(self.a, (0, 1))
        self.cog.task_credit.assert_not_awaited()
        ledger = Ledger(self.cog.ledger.path)
        self.assertIsNone(ledger.share_bonus(1, 10, 30, session, 1, 2_000_000_300))
        self.assertEqual(ledger.profile(1, 10)['total'], 1)
        with connect_sqlite(ledger.path) as db:
            self.assertEqual(db.execute('SELECT total FROM role_jobs').fetchall(), [(1,)])
            self.assertEqual(db.execute('SELECT points FROM periods').fetchall(), [(1,)])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM cooldowns').fetchone(), (0,))
        ledger.configure(1, mode='off')
        self.assertIsNone(ledger.share_bonus(1, 10, 30, session, 2, 2_000_000_600))

    async def test_disconnect_while_stream_award_waits_for_lock(self):
        await self.voice_change(0, self.a, self_stream=True)
        await self.cog.lock.acquire()
        pending = asyncio.create_task(self.voice_change(301, self.a, self_stream=False))
        await asyncio.sleep(0)
        self.assertTrue(self.cog.share_due)
        await self.cog.on_disconnect()
        self.cog.lock.release()
        await pending
        self.assertEqual(self.voice_xp(10), 0)

    async def test_rapid_stop_even_when_cache_already_shows_restart(self):
        await self.voice_change(0, self.a, self_stream=True)
        stopped = types.SimpleNamespace(**vars(self.a.voice))
        stopped.self_stream = False
        with self.clock(299):
            await self.cog.on_voice_state_update(self.a, self.a.voice, stopped)
        await self.tick(300)
        self.assertEqual(self.voice_xp(10), 25)
        await self.tick(599)
        self.assertEqual(self.voice_xp(10), 26)

    async def test_excluded_peer_role_preserves_stream_without_voice_event(self):
        self.cog.cfg = self.cog.ledger.configure(1, mode='preview', excluded_roles=[99])
        await self.voice_change(0, self.a, self_stream=True)
        before = types.SimpleNamespace(**vars(self.b))
        self.b.roles = [types.SimpleNamespace(id=99)]
        with self.clock(299):
            await self.cog.on_member_update(before, self.b)
        self.assertEqual(self.cog.share_windows[(30, 10)].start, 0)
        await self.tick(301)
        self.assertEqual((self.voice_xp(10), self.voice_xp(11)), (26, 0))

    def cached_changes(self, events):
        # discord.py queues callbacks, mutating the cached after objects first.
        guild = self.guild
        if not hasattr(guild, '_voice_states'):
            guild._voice_states = {}
            guild.get_member = {m.id: m for m in self.channel.members}.get
            guild.get_channel = {room.id: room for room in guild.voice_channels}.get

        def update(uid, channel_id=30, **flags):
            payload = dict(user_id=str(uid), session_id='test', **flags)
            return levels.discord.Guild._update_voice_state(guild, payload, channel_id)

        queued = [update(uid, **flags) for uid, flags in events]
        for room in guild.voice_channels:
            room.members = levels.discord.VoiceChannel.members.fget(room)
        for member, _, _ in queued:
            member.voice = guild._voice_states.get(member.id)
        return queued

    async def queued_changes(self, initially_sharing, peer_deaf, events, *, settle=True, pending=False,
                             peer_here=True):
        if hasattr(self.guild, '_voice_states'):
            self.guild._voice_states.clear()
        self.b.voice = None
        initial = [(10, dict(self_stream=initially_sharing))]
        if peer_here:
            initial.append((11, dict(self_deaf=peer_deaf)))
        for third in self.channel.members:
            if third.id == 12:
                initial.append((12, dict(self_deaf=third.voice.self_deaf, suppress=third.voice.suppress)))
        self.cached_changes(initial)
        self.cog.reset_voice_clocks()
        self.cog.reconcile_voice_members(self.channel, 0)
        if pending:
            self.cog.voice_clock[(30, 10)] = 240
            self.cog.pending_pair_tasks[(30, 10)] = 0
        with self.clock(299):
            for event in self.cached_changes(events):
                await self.cog.on_voice_state_update(*event)
        if settle:
            await self.tick(300)
            await self.tick(300)

    async def test_queued_joins_and_departures_match_ordered_eligibility(self):
        for sharing, paired in ((True, False), (True, True), (False, True)):
            for length in range(1, 5):
                for order in itertools.product('AB', repeat=length):
                    with self.subTest(sharing=sharing, paired=paired, order=order):
                        stream, here = sharing, paired
                        continuous = True
                        events = []
                        for actor in order:
                            if actor == 'A':
                                stream = not stream
                                events.append((10, dict(self_stream=stream)))
                            else:
                                here = not here
                                events.append((11, dict(channel_id=30 if here else None)))
                            continuous = continuous and (stream or here)
                        await self.queued_changes(sharing, False, events, settle=False, peer_here=paired)
                        expected = 0 if continuous else (299 if stream or here else None)
                        self.assertEqual(self.cog.voice_clock.get((30, 10)), expected)
                        self.assertEqual(self.cog.voice_clock.get((30, 11)),
                                         (0 if paired and 'B' not in order else 299) if here else None)
                        await asyncio.sleep(0)
                        self.assertFalse(self.cog.voice_edges)

    async def test_peer_joins_after_solo_restart_breaks_voice(self):
        await self.queued_changes(True, False, [(10, dict(self_stream=False)), (10, dict(self_stream=True)),
                                                (11, {})], peer_here=False)
        self.assertEqual((self.voice_xp(10), self.voice_xp(11)), (0, 0))
        await self.tick(599)
        self.assertEqual((self.voice_xp(10), self.voice_xp(11)), (26, 25))

    async def test_peer_joins_before_solo_restart_keeps_voice_only(self):
        await self.queued_changes(True, False, [(11, {}), (10, dict(self_stream=False)),
                                                (10, dict(self_stream=True))], peer_here=False)
        self.assertEqual((self.voice_xp(10), self.voice_xp(11)), (25, 0))
        self.assertEqual(self.cog.ledger.daily_task_count(1, 10, 'voice', 2_000_000_300), 0)

    async def test_multiple_moves_and_return_cannot_restore_own_clock(self):
        self.guild.voice_channels.extend([self.make_channel(31), self.make_channel(32)])
        await self.queued_changes(True, False, [(10, dict(channel_id=31)), (11, dict(self_stream=True)),
                                                (10, dict(channel_id=32)), (10, dict(self_stream=True))])
        self.assertEqual(self.cog.voice_clock, {(30, 10): 299, (30, 11): 299})
        self.assertEqual((self.voice_xp(10), self.voice_xp(11)), (0, 0))
        self.assertEqual(self.cog.share_windows[(30, 10)].start, 299)

    async def prepare_completed_shares(self, *, both=False):
        self.cached_changes([(10, dict(self_stream=True)), (11, dict(self_stream=both))])
        self.cog.reset_voice_clocks()
        self.cog.reconcile_voice_members(self.channel, 1)
        for second in range(30, 301, 30):
            await self.tick(second)

    async def test_departure_before_stop_preserves_completed_peer_share(self):
        await self.prepare_completed_shares()
        with self.clock(302):
            for event in self.cached_changes([(11, dict(channel_id=None)), (10, dict(self_stream=False))]):
                await self.cog.on_voice_state_update(*event)
        await self.tick(330)
        self.assertEqual((self.voice_xp(10), self.voice_xp(11)), (1, 0))
        self.assertFalse(self.cog.share_windows)

    async def test_stop_before_departure_preserves_share_after_regular_voice_award(self):
        self.cached_changes([(10, {}), (11, {})])
        with self.clock(1):
            await self.cog.on_voice_state_update(*self.cached_changes([(10, dict(self_stream=True))])[0])
        for second in range(30, 301, 30):
            await self.tick(second)
        self.assertEqual((self.voice_xp(10), self.voice_xp(11)), (25, 25))
        with self.clock(302):
            for event in self.cached_changes([(10, dict(self_stream=False)), (11, dict(channel_id=None))]):
                await self.cog.on_voice_state_update(*event)
        await self.tick(330)
        self.assertEqual((self.voice_xp(10), self.voice_xp(11)), (26, 25))

    async def test_late_confirmation_cannot_extend_an_incomplete_share(self):
        await self.prepare_completed_shares()
        peer, stop = self.cached_changes([(11, dict(channel_id=None)), (10, dict(self_stream=False))])
        with self.clock(300):
            await self.cog.on_voice_state_update(*peer)
        with self.clock(302):
            await self.cog.on_voice_state_update(*stop)
        self.assertEqual(self.voice_xp(10), 0)
        self.assertFalse(self.cog.share_windows)

    async def test_unconfirmed_share_cannot_survive_revocation_disconnect_or_deleted_room(self):
        self.cog.cfg = self.cog.ledger.configure(1, mode='preview', excluded_roles=[99])
        for reason in ('revoked', 'disconnect', 'deleted'):
            with self.subTest(reason=reason):
                self.a.roles = []
                self.cog.gateway_confirmed = True
                await self.prepare_completed_shares()
                peer, stop = self.cached_changes([(11, dict(channel_id=None)), (10, dict(self_stream=False))])
                with self.clock(302):
                    await self.cog.on_voice_state_update(*peer)
                    if reason == 'revoked':
                        self.a.roles = [types.SimpleNamespace(id=99)]
                    elif reason == 'disconnect':
                        await self.cog.on_disconnect()
                        self.cog.gateway_confirmed = True
                    else:
                        self.guild.voice_channels.clear()
                        await self.tick(330)
                    await self.cog.on_voice_state_update(*stop)
                self.assertEqual(self.voice_xp(10), 0)
                self.assertFalse(self.cog.share_windows)

    async def test_both_departures_settle_once_when_callbacks_wait_for_database(self):
        await self.prepare_completed_shares(both=True)
        with self.clock(302):
            for event in self.cached_changes([(10, dict(channel_id=None)), (11, dict(channel_id=None))]):
                await self.cog.on_voice_state_update(*event)
                await self.cog.on_voice_state_update(*event)
        await self.tick(330)
        self.assertEqual((self.voice_xp(10), self.voice_xp(11)), (1, 1))
        self.assertFalse(self.cog.share_windows)

    async def test_reverse_departures_settle_once_with_concurrent_callbacks(self):
        await self.prepare_completed_shares(both=True)
        with self.clock(302):
            events = self.cached_changes([(11, dict(channel_id=None)), (10, dict(channel_id=None))])
            await asyncio.gather(*(self.cog.on_voice_state_update(*event) for event in events))
        await self.tick(330)
        self.assertEqual((self.voice_xp(10), self.voice_xp(11)), (1, 1))

    async def test_missing_owner_confirmation_does_not_pay_on_later_stop(self):
        await self.prepare_completed_shares()
        peer, stop = self.cached_changes([(11, dict(channel_id=None)), (10, dict(self_stream=False))])
        with self.clock(302):
            await self.cog.on_voice_state_update(*peer)
        await self.tick(330)
        with self.clock(331):
            await self.cog.on_voice_state_update(*stop)
        self.assertEqual(self.voice_xp(10), 0)

    async def test_queued_voice_clock_matches_ordered_eligibility(self):
        # All initially eligible A states and all 1–4 event interleavings.
        for sharing, deaf in ((True, True), (True, False), (False, False)):
            for length in range(1, 5):
                for order in itertools.product('AB', repeat=length):
                    with self.subTest(sharing=sharing, deaf=deaf, order=order):
                        stream, blocked = sharing, deaf
                        continuous = True
                        events = []
                        for actor in order:
                            if actor == 'A':
                                stream = not stream
                                events.append((10, dict(self_stream=stream)))
                            else:
                                blocked = not blocked
                                events.append((11, dict(self_deaf=blocked)))
                            continuous = continuous and (stream or not blocked)
                        await self.queued_changes(sharing, deaf, events, settle=False)
                        self.assertEqual(self.cog.voice_clock.get((30, 10)) == 0, continuous)
                        await asyncio.sleep(0)
                        self.assertFalse(self.cog.voice_edges)

    async def test_start_sharing_before_peer_leaves_keeps_voice_only(self):
        await self.queued_changes(False, False, [(10, dict(self_stream=True)), (11, dict(channel_id=None))])
        self.assertIsNone(self.b.voice)
        self.assertEqual((self.voice_xp(10), self.voice_xp(11)), (25, 0))
        self.assertEqual(self.cog.voice_clock, {(30, 10): 300})
        self.assertFalse(self.cog.paired_since)
        self.assertEqual(self.cog.ledger.daily_task_count(1, 10, 'voice', 2_000_000_300), 0)
        await self.tick(599)
        self.assertEqual(self.voice_xp(10), 26)

    async def test_peer_leaves_before_sharing_restarts_voice(self):
        await self.queued_changes(False, False, [(11, dict(channel_id=None)), (10, dict(self_stream=True))])
        self.assertEqual(self.cog.voice_clock, {(30, 10): 299})
        self.assertEqual(self.voice_xp(10), 0)
        await self.tick(599)
        self.assertEqual((self.voice_xp(10), self.voice_xp(11)), (26, 0))

    async def test_start_sharing_before_peer_moves_keeps_voice_not_pending_task(self):
        self.guild.voice_channels.append(self.make_channel(31))
        await self.queued_changes(False, False, [(10, dict(self_stream=True)), (11, dict(channel_id=31))],
                                  pending=True)
        self.assertEqual(self.b.voice.channel.id, 31)
        self.assertEqual(self.cog.voice_clock, {(30, 10): 240})
        self.assertFalse(self.cog.pending_pair_tasks)
        self.assertFalse(self.cog.paired_since)
        await self.tick(540)
        self.assertEqual((self.voice_xp(10), self.voice_xp(11)), (25, 0))
        self.assertEqual(self.cog.ledger.daily_task_count(1, 10, 'voice', 2_000_000_540), 0)

    async def test_ineligible_departure_cannot_bridge_solo_share_gap(self):
        for excluded in ('deaf', 'bot', 'role'):
            with self.subTest(excluded=excluded):
                self.channel.members = [self.a, self.b]
                self.cog.cfg = self.cog.ledger.configure(1, mode='preview', excluded_roles=[99])
                self.b.bot = excluded == 'bot'
                self.b.roles = [types.SimpleNamespace(id=99)] if excluded == 'role' else []
                await self.queued_changes(True, excluded == 'deaf', [
                    (10, dict(self_stream=False)), (10, dict(self_stream=True)), (11, dict(channel_id=None))])
                self.assertEqual(self.cog.voice_clock, {(30, 10): 299})
                self.assertEqual((self.voice_xp(10), self.voice_xp(11)), (0, 0))

    async def test_start_sharing_before_peer_deafens_keeps_voice(self):
        await self.queued_changes(False, False, [(10, dict(self_stream=True)), (11, dict(self_deaf=True))])
        self.assertEqual((self.voice_xp(10), self.voice_xp(11)), (25, 0))
        self.assertEqual(self.cog.ledger.daily_task_count(1, 10, 'voice', 2_000_000_300), 0)

    async def test_solo_restart_before_peer_returns_breaks_voice(self):
        await self.queued_changes(True, True, [(10, dict(self_stream=False)), (10, dict(self_stream=True)),
                                               (11, dict(self_deaf=False))])
        self.assertEqual(self.voice_xp(10), 0)
        await self.tick(599)
        self.assertEqual(self.voice_xp(10), 26)

    async def test_stream_gap_during_brief_peer_absence_breaks_voice(self):
        await self.queued_changes(True, False, [(11, dict(self_deaf=True)), (10, dict(self_stream=False)),
                                                (10, dict(self_stream=True)), (11, dict(self_deaf=False))])
        self.assertEqual(self.voice_xp(10), 0)

    async def test_peer_returns_before_stream_gap_keeps_voice(self):
        await self.queued_changes(True, True, [(11, dict(self_deaf=False)), (10, dict(self_stream=False)),
                                               (10, dict(self_stream=True))])
        self.assertEqual(self.voice_xp(10), 25)

    async def test_inactive_third_listener_neither_breaks_nor_supplies_pair(self):
        third = self.make_member(12)
        third.voice.self_deaf = True
        self.channel.members.append(third)
        await self.queued_changes(False, False, [(10, dict(self_stream=True)), (11, dict(self_deaf=True))])
        self.assertEqual(self.voice_xp(10), 25)
        self.assertEqual(self.voice_xp(12), 0)

    async def test_solo_gap_with_stage_listener_still_resets_clock(self):
        third = self.make_member(12)
        third.voice.suppress = True
        self.channel.members.append(third)
        await self.queued_changes(True, True, [(10, dict(self_stream=False)), (10, dict(self_stream=True)),
                                               (11, dict(self_deaf=False))])
        self.assertEqual((self.voice_xp(10), self.voice_xp(12)), (0, 0))

    async def test_continuous_third_player_preserves_pair_through_switches(self):
        self.channel.members.append(self.make_member(12))
        await self.queued_changes(True, True, [(10, dict(self_stream=False)), (10, dict(self_stream=True)),
                                               (11, dict(self_deaf=False))])
        self.assertEqual((self.voice_xp(10), self.voice_xp(12)), (25, 25))
        self.assertEqual(self.cog.ledger.daily_task_count(1, 10, 'voice', 2_000_000_300), 1)

    async def test_overlapping_absences_preserve_stream_but_reset_teammate_task(self):
        self.channel.members.append(self.make_member(12))
        await self.queued_changes(True, False, [(11, dict(self_deaf=True)), (12, dict(self_deaf=True)),
                                                (11, dict(self_deaf=False)), (12, dict(self_deaf=False))])
        self.assertEqual(self.voice_xp(10), 26)
        self.assertEqual(self.cog.ledger.daily_task_count(1, 10, 'voice', 2_000_000_300), 0)

    async def test_alternating_peers_preserve_earned_and_pending_pair_progress(self):
        third = self.make_member(12)
        self.channel.members.append(third)
        events = [(11, dict(self_deaf=True)), (11, dict(self_deaf=False)), (12, dict(self_deaf=True))]
        await self.queued_changes(True, False, events)
        self.assertEqual(self.cog.ledger.daily_task_count(1, 10, 'voice', 2_000_000_300), 1)
        third.voice.self_deaf = False
        await self.queued_changes(True, False, events, settle=False, pending=True)
        self.assertEqual(self.cog.voice_clock[(30, 10)], 240)
        self.assertEqual(self.cog.paired_since[(30, 10)], 0)
        self.assertEqual(self.cog.pending_pair_tasks[(30, 10)], 0)

    async def rapid_toggle(self, member, initial, interrupted):
        # Replay discord.py updating the same cached VoiceState twice before
        # dispatching either callback. Only the before states are snapshots.
        guild = types.SimpleNamespace(_voice_states={}, get_channel=lambda _: self.channel,
                                      get_member=lambda _: member)

        def update(data):
            payload = dict(user_id=str(member.id), session_id='test', **data)
            return levels.discord.Guild._update_voice_state(guild, payload, 30)

        _, _, member.voice = update(initial)
        if member is self.b:
            await self.voice_change(0, self.a, self_stream=True)
        else:
            await self.tick(0)
        stop = update(interrupted)
        restart = update(initial)
        self.assertIs(stop[2], restart[2])
        with self.clock(299):
            await self.cog.on_voice_state_update(*stop)
            await self.cog.on_voice_state_update(*restart)
        await self.tick(300)

    async def test_shared_after_stream_restart(self):
        await self.rapid_toggle(self.a, dict(self_stream=True), dict(self_stream=False))
        self.assertEqual(self.voice_xp(10), 25)
        await self.tick(599)
        self.assertEqual(self.voice_xp(10), 26)

    async def test_solo_rapid_restart_resets_voice_and_share_together(self):
        self.channel.members = [self.a]
        await self.rapid_toggle(self.a, dict(self_stream=True), dict(self_stream=False))
        self.assertEqual(self.voice_xp(10), 0)
        await self.tick(599)
        self.assertEqual(self.voice_xp(10), 26)

    async def test_shared_after_only_peer_deafens_briefly(self):
        await self.rapid_toggle(self.b, dict(self_deaf=False), dict(self_deaf=True))
        self.assertEqual(self.voice_xp(10), 26)
        self.assertEqual(self.cog.ledger.daily_task_count(1, 10, 'voice', 2_000_000_300), 0)

    async def test_peer_exclusion_between_ticks_preserves_completed_segment(self):
        self.cog.cfg = self.cog.ledger.configure(1, mode='preview', excluded_roles=[99])
        await self.voice_change(0, self.a, self_stream=True)
        before = types.SimpleNamespace(**vars(self.b))
        self.b.roles = [types.SimpleNamespace(id=99)]
        with self.clock(301):
            await self.cog.on_member_update(before, self.b)
        self.assertEqual(self.voice_xp(10), 1)
        self.assertEqual(self.cog.share_windows[(30, 10)].segments, 1)
        await self.tick(330)
        self.assertEqual(self.voice_xp(10), 26)

    async def test_peer_role_restored_before_dispatch_preserves_sharing_only(self):
        self.cog.cfg = self.cog.ledger.configure(1, mode='preview', excluded_roles=[99])
        await self.voice_change(0, self.a, self_stream=True)
        before = types.SimpleNamespace(**vars(self.b))
        before.roles = [types.SimpleNamespace(id=99)]
        with self.clock(299):
            await self.cog.on_member_update(before, self.b)
        await self.tick(300)
        self.assertEqual(self.voice_xp(10), 26)
        self.assertEqual(self.cog.ledger.daily_task_count(1, 10, 'voice', 2_000_000_300), 0)

    async def test_two_simultaneous_settlements_and_hong_kong_week_boundary(self):
        from datetime import datetime, timedelta, timezone
        monday = datetime(2026, 12, 14, tzinfo=timezone(timedelta(hours=8))).timestamp()
        await self.voice_change(0, self.a, self_stream=True)
        with patch.object(levels, 'time', types.SimpleNamespace(
                monotonic=lambda: 310, time=lambda: monday+9)):
            self.cog.reconcile_voice_members(self.channel, 310)
            await asyncio.gather(self.cog.settle_shares(), self.cog.settle_shares())
        with connect_sqlite(self.cog.ledger.path) as db:
            self.assertEqual(db.execute('SELECT week,points FROM periods').fetchall(),
                             [(levels.calendar(monday-1)[1], 1)])
