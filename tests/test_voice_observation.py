"""No release, external clients, private data, or manual acknowledgements."""
import asyncio
from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from core import voice_probe_ipc as ipc
from features import voice_confirmation as confirmation
from scripts import backup_runtime, inspect_round_readiness
import test_live_voice
from test_voice_confirmation import admin_fixture, frame
from test_gateway_reader import fixture
from scripts.voice_observation import Context, Finding, Observer as Rehearsal, Restore


class ObservationFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / 'cogs').mkdir()
        self.plans = self.root / 'squad_plans.json'
        self.plans.write_text('{"schema":2,"plans":{}}')
        (self.root / 'squad_cards.json').write_text('{"sessions":{}}')
        db = sqlite3.connect(self.root / 'community_stats.sqlite3')
        self.addCleanup(db.close)
        db.executescript("CREATE TABLE squad_interest_delivery(session_id TEXT,users TEXT,state TEXT);"
                         "CREATE TABLE squad_ended_sessions(session_id TEXT); CREATE TABLE squad_card_posts(state TEXT);")
        self.db = db
        self.live = test_live_voice.LiveVoiceTests()
        await self.live.asyncSetUp()
        self.live.guild.owner_id = 12
        monitor = self.live.monitor
        self.probe = ipc._Probe(monitor.read_count, 'a'*40, 'abc', monitor.current_revision)
        self.cog, self.inter = admin_fixture(self.probe)
        self.cog.bot = self.live.client
        self.cog.bot._voice_monitor = monitor
        self.cog.bot._voice_probe = self.probe
        self.inter.guild = self.live.guild
        self.inter.guild_id = self.live.guild.id
        self.admin = self.inter.user = self.live.guild.get_member(12)
        self.enterContext(patch.object(confirmation, '_GUILD', self.live.guild.id))
        self.enterContext(patch('cogs.community_levels.config.GUILD_ID', self.live.guild.id))
        self.expected = self.current = Context('b'*40, 'a'*40, 'abc', '123.2', object())
        self.now = 100.
        self.trial = Rehearsal(lambda: self.now)
        self.backup = AsyncMock(side_effect=self.copy)
        self.report = AsyncMock(side_effect=self.page_one)

    def inspect(self):
        return inspect_round_readiness.inspect(self.root, {}, app_root=self.root, snapshot=True)

    async def copy(self, context, challenge):
        _, manifest = backup_runtime.backup(self.root, context.target, environ={})
        digest, = [row['sha256'] for row in manifest['files'] if row['path'] == self.plans.name]
        return Restore(replace(context, target=manifest['target_sha']), challenge, digest, manifest['ready'])

    async def page_one(self, cog, inter, challenge):
        await cog.voice_check.callback(cog, inter, 1)
        inter.response.defer.assert_awaited_once_with(ephemeral=True)
        inter.followup.send.assert_awaited_once()
        reply = inter.followup.send.await_args
        self.assertTrue(reply.kwargs['ephemeral'])
        self.assertFalse(reply.kwargs['allowed_mentions'].to_dict()['parse'])
        self.assertNotIn('view', reply.kwargs)
        self.assertIn('真人 0 人', reply.args[0])
        return challenge

    async def observe(self):
        return await self.trial._sample(self.expected, lambda: self.current, self.live.monitor,
                                        self.cog, self.inter, self.inspect, self.backup, self.report,
                                        admin=self.admin, fresh=lambda: None)


class ObservationTests(ObservationFixture):
    async def test_empty_private_page_without_click_never_satisfies_installed_pair(self):
        self.assertIs(await self.observe(), Finding.EMPTY_OBSERVED)
        self.assertEqual(self.live.fetch.await_count, 2)
        self.assertEqual(self.live.query.await_count, 2)
        self.assertIsNone(self.probe.pair)
        self.assertIsNone(self.probe.pending_manual())
        self.assertIsNone(self.probe.confirmed)
        self.assertIs(await self.observe(), Finding.UNKNOWN)
        self.assertEqual(self.backup.await_count, 1)
        self.assertEqual(self.report.await_count, 1)
        with self.assertRaises(TypeError):
            bool(Finding.EMPTY_OBSERVED)
        # Real v2 still rejects a missing manual observation on the same context.
        self.assertEqual(await self.probe.sample(frame('preflight', 'd')), 0)
        self.assertIsNone(await self.probe.sample(frame('after-backup', 'e')))

    async def test_voice_afk_and_stage_hold_before_backup(self):
        for cid in (101, 102, 103):
            self.trial = Rehearsal()
            self.live.guild._voice_states.update(fixture((13, cid))._voice_states)
            await self.live.event('VOICE_STATE_UPDATE', dict(guild_id=1, user_id=13, channel_id=cid))
            self.assertIs(await self.observe(), Finding.BUSY)
        self.backup.assert_not_awaited()

    async def test_join_leave_during_backup_even_if_empty_again(self):
        async def changed(*args):
            row = await self.copy(*args)
            self.live.guild._voice_states.update(fixture((13, 102))._voice_states)
            await self.live.event('VOICE_STATE_UPDATE', dict(guild_id=1, user_id=13, channel_id=102))
            self.live.guild._voice_states.clear()
            await self.live.event('VOICE_STATE_UPDATE', dict(guild_id=1, user_id=13, channel_id=None))
            return row
        self.backup.side_effect = changed
        self.assertIs(await self.observe(), Finding.UNKNOWN)
        self.report.assert_not_awaited()

    async def test_change_during_receipt_or_unknown_delivery_stops(self):
        for case in ('identity', 'channel', 'permission', 'timer', 'connection', 'restart',
                     'lost', 'timeout', 'stale', 'probe'):
            with self.subTest(case=case):
                async def changed(cog, inter, challenge):
                    if case == 'identity':
                        inter.user = self.live.guild.get_member(13)
                    if case == 'channel':
                        inter.channel_id = 42
                    if case == 'permission':
                        self.live.guild.owner_id = 14
                    if case == 'timer':
                        cog.voice_tick.failed.return_value = True
                    if case == 'connection':
                        self.live.monitor.dispatch('disconnect')
                        await self.live.connect()
                    if case == 'restart':
                        cog.bot._voice_monitor = object()
                    if case == 'timeout':
                        self.now += ipc.MANUAL_CONFIRM
                    if case == 'probe':
                        cog.bot._voice_probe = ipc._Probe(self.live.monitor.read_count, 'a'*40, 'abc')
                    if case == 'stale':
                        return object()
                    return None if case == 'lost' else challenge
                self.report.side_effect = changed
                self.trial = Rehearsal(lambda: self.now)
                self.assertIs(await self.observe(), Finding.UNKNOWN)
                self.inter.channel_id = confirmation._ADMIN_CHANNEL
                self.inter.user = self.live.guild.get_member(12)
                self.live.guild.owner_id = 12
                self.cog.voice_tick.failed.return_value = False
                self.cog.bot._voice_monitor = self.live.monitor
                self.cog.bot._voice_probe = self.probe
        self.assertEqual(self.report.await_count, 10)

    async def test_wrong_initial_admin_runtime_or_active_plan_stops_before_copy(self):
        with patch.object(self, 'admin', self.live.guild.get_member(13)):
            self.assertIs(await self.observe(), Finding.UNKNOWN)
        self.trial = Rehearsal()
        with patch.object(self.probe, 'running', 'f'*40):
            self.assertIs(await self.observe(), Finding.UNKNOWN)
        self.trial = Rehearsal()
        with patch.object(self, 'inspect', return_value=dict(self.inspect(), active_plans_present=True)):
            self.assertIs(await self.observe(), Finding.UNKNOWN)
        self.backup.assert_not_awaited()
        self.report.assert_not_awaited()

    async def test_wrong_target_runtime_machine_attempt_or_claim(self):
        for change in (dict(target='d'*40), dict(running='e'*40), dict(machine='123'),
                       dict(attempt='123.3'), dict(owner=object()), None):
            async def switched(*args):
                self.current = replace(self.expected, **change) if change else None
                return await self.copy(*args)
            self.current = self.expected
            self.trial = Rehearsal()
            self.backup.side_effect = switched
            self.assertIs(await self.observe(), Finding.UNKNOWN)
        self.assertEqual(self.backup.await_count, 6)
        self.report.assert_not_awaited()

    async def test_restore_failure_replayed_receipt_plan_change_or_pending_work(self):
        for case in ('failed', 'stale', 'mismatch', 'late', 'backwards', 'mutated', 'pending'):
            with self.subTest(case=case):
                async def altered(*args):
                    row = await self.copy(*args)
                    if case == 'failed':
                        return replace(row, verified=1)
                    if case == 'stale':
                        return replace(row, challenge=object())
                    if case == 'mismatch':
                        return replace(row, snapshot='e'*64)
                    if case == 'late':
                        self.now += ipc.PAIR_WINDOW
                    if case == 'backwards':
                        self.now -= 1
                    if case == 'mutated':
                        self.plans.write_text('{"schema":2,"plans":{}} ')
                    if case == 'pending':
                        self.db.execute("INSERT INTO squad_card_posts VALUES ('uncertain')")
                        self.db.commit()
                    return row
                self.trial = Rehearsal(lambda: self.now)
                self.backup.side_effect = altered
                self.report.side_effect = lambda cog, inter, challenge: challenge
                self.assertIs(await self.observe(), Finding.UNKNOWN)
        self.assertEqual(self.backup.await_count, 7)

    async def test_final_read_rejects_late_unknown_occupied_or_non_integer(self):
        for result in (None, False, 1, '0', 0):
            async def final():
                if result == 0 and type(result) is int:
                    self.now += 5
                return result
            self.trial = Rehearsal(lambda: self.now)
            self.report.side_effect = lambda cog, inter, challenge: challenge
            original = self.live.monitor.read_count
            async def read():
                return await original() if read_mock.await_count == 1 else await final()
            with patch.object(self.live.monitor, 'read_count', side_effect=read) as read_mock:
                self.assertIs(await self.observe(), Finding.BUSY if result == 1 else Finding.UNKNOWN)
                self.assertEqual(read_mock.await_count, 2)

    async def test_preparing_final_read_cannot_extend_report_deadline(self):
        inspect = self.inspect
        def slow():
            if self.report.await_count:
                self.now += 1
            return inspect()
        async def delayed(cog, inter, challenge):
            self.now += ipc.MANUAL_CONFIRM - 1
            return challenge
        self.report.side_effect = delayed
        with patch.object(self, 'inspect', slow):
            self.assertIs(await self.observe(), Finding.UNKNOWN)
        self.assertEqual(self.report.await_count, 1)
        self.assertEqual(self.live.fetch.await_count, 1)

    async def test_pending_work_during_final_read_vetoes_empty(self):
        original = self.live.monitor.read_count
        async def read():
            count = await original()
            if read_mock.await_count == 2:
                self.db.execute("INSERT INTO squad_card_posts VALUES ('uncertain')")
                self.db.commit()
            return count
        with patch.object(self.live.monitor, 'read_count', side_effect=read) as read_mock:
            self.assertIs(await self.observe(), Finding.UNKNOWN)
            self.assertEqual(read_mock.await_count, 2)

    async def test_concurrent_and_cancelled_attempt_stays_consumed(self):
        waiting = asyncio.Event()
        async def stall(*args):
            waiting.set()
            await asyncio.Future()
        self.backup.side_effect = stall
        task = asyncio.create_task(self.observe())
        try:
            await asyncio.wait_for(waiting.wait(), 2)
            self.assertIs(await self.observe(), Finding.UNKNOWN)
            other = replace(self.expected, attempt='123.3')
            with patch.object(self, 'expected', other), patch.object(self, 'current', other):
                self.assertIs(await self.observe(), Finding.UNKNOWN)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertIs(await self.observe(), Finding.UNKNOWN)
        self.backup.assert_awaited_once()
