"""Offline Gateway dispatch, private command and resident publication boundary."""
import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch
import struct

import test_live_voice
from test_gateway_reader import fixture
from test_voice_confirmation import admin_fixture, frame, report
from test_resident_release import A, B, C, packet
from core import voice_probe_ipc as ipc
from features import resident_search as resident
from features.voice_confirmation import compare_inventory, projected_count


class Activation(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.live = test_live_voice.LiveVoiceTests()
        await self.live.asyncSetUp()
        self.monitor = self.live.monitor
        self.owner = resident.ResidentSearch(A)
        self.addAsyncCleanup(self.owner.close)
        self.probe = ipc._Probe(lambda: compare_inventory(self.monitor), A, 'abc',
                                self.monitor.current_revision, lambda: projected_count(self.monitor))
        self.cog, self.inter = admin_fixture(self.probe)
        self.probe.activation_events = self.monitor.activation_events
        self.owner.voice_probe = self.probe
        self.live.client.get_cog = lambda name: self.cog if name == 'CommunityLevels' else None

    async def test_no_interaction_comparison_is_not_an_ack(self):
        for occupants, expected in [((), 0), (((11, 101), (12, 101), (13, 102), (14, 103)), 3)]:
            self.live.guild = fixture(*occupants)
            await self.live.baseline()
            self.assertEqual(await self.probe.read_count(), expected)
        self.assertEqual(self.live.fetch.await_count, 2)
        self.assertEqual(self.live.query.await_count, 2)
        self.inter.followup.send.assert_not_awaited()
        self.assertIsNone(self.probe.confirmed)
        with self.assertRaises(ValueError):
            self.probe.stage_feature(A, B)
        with patch('cogs.community_levels._voice_rooms', return_value=[]):
            self.assertIsNone(await self.probe.read_count())
        self.cog.gateway_confirmed = False
        self.assertIsNone(await self.probe.read_count())

    async def arm(self):
        self.assertEqual(await self.probe.sample(frame('preflight', 'd')), 0)
        wait = asyncio.create_task(self.probe.sample(frame('manual', 'e')))
        self.addCleanup(wait.cancel)
        await asyncio.sleep(0)
        view = await report(self.cog, self.inter)
        self.assertFalse(wait.done())
        await view.children[0].callback(self.inter)
        self.assertEqual(await wait, 0)
        self.assertEqual(await self.probe.sample(frame('after-backup', 'f')), 0)
        await asyncio.wait_for(view._expiry, 1)

    async def test_stable_once(self):
        await self.arm()
        async def deliver():
            reader = asyncio.StreamReader()
            reader.feed_data(resident.encode(packet()) + b'\n')
            reader.feed_eof()
            writer = Mock(drain=AsyncMock())
            writer.get_extra_info.return_value.getsockopt.return_value = struct.pack('3i', 1, 0, 0)
            with patch.object(resident.socket, 'SO_PEERCRED', 17, create=True):
                await self.owner._receive(reader, writer, production=True)
            return writer
        (await deliver()).write.assert_called_once()
        self.assertEqual(self.owner.active, B)
        with self.assertRaises(ValueError):
            self.probe.stage_feature(A, B)

    async def test_wrong_target_consumes_receipt(self):
        await self.arm()
        for target in (C, B):
            with self.assertRaises(ValueError):
                self.probe.stage_feature(A, target)

    async def test_expired_or_replaced_receipt(self):
        await self.arm()
        commit = self.probe.stage_feature(A, B)
        with patch.object(ipc, 'monotonic', return_value=ipc.monotonic() + 5):
            with self.assertRaises(ValueError):
                commit()
        with self.assertRaises(ValueError):
            commit()

    async def test_new_pair_revokes_staged_worker(self):
        await self.arm()
        commit = self.probe.stage_feature(A, B)
        self.assertEqual(await self.probe.sample(ipc.pair_request(
            'preflight', C, A, 'abc', '123.3', '1'*32, '2'*32)), 0)
        with self.assertRaises(ValueError):
            commit()

    async def check_veto(self, change):
        await self.arm()
        prepare = resident.prepare
        staged = []

        async def interrupt(*args):
            version = await prepare(*args)
            staged.append(version.process)
            await change()
            return version

        with patch.object(resident, 'prepare', interrupt):
            with self.assertRaisesRegex(ValueError, 'voice changed'):
                await self.owner.install(packet(), supervised=True)
        self.assertEqual(self.owner.active, A)
        self.assertIsNone(self.owner.worker)
        self.assertIsNotNone(staged[0].returncode)
        with self.assertRaises(ValueError):
            self.probe.stage_feature(A, B)

    async def join(self):
        self.live.guild._voice_states.update(fixture((12, 101))._voice_states)
        await self.live.event('VOICE_STATE_UPDATE', dict(guild_id=1, user_id=12, channel_id=101))

    def attach_voice_parser(self):
        from discord.state import ConnectionState
        from types import SimpleNamespace
        guild = self.live.guild
        state = SimpleNamespace(user=guild.me, member_cache_flags=guild._state.member_cache_flags,
                                _get_guild=self.live.client.get_guild, dispatch=self.monitor.dispatch)
        self.live.client.ws._discord_parsers['VOICE_STATE_UPDATE'] = (
            lambda data: ConnectionState.parse_voice_state_update(state, data))

    async def test_inconsistent_sdk_events_are_not_join_evidence(self):
        import discord
        guild = self.live.guild
        self.attach_voice_parser()
        text = discord.TextChannel(state=guild._state, guild=guild,
                                   data=dict(id=104, name='fixture', type=0, position=0))
        guild._channels[text.id] = text
        async def change():
            await self.live.event('VOICE_STATE_UPDATE', dict(
                guild_id=1, user_id=13, channel_id=104, session_id='fixture'))
            await self.live.event('VOICE_STATE_UPDATE', dict(
                guild_id=1, user_id=999, channel_id=102, session_id='fixture',
                member=dict(user=dict(id=14, username='fixture', discriminator='0',
                                      avatar=None, bot=False), roles=[], flags=0)))
        with self.assertLogs('core.voice_probe_ipc', 'WARNING') as logs:
            await self.check_veto(change)
        self.assertIn('joined=False disconnected=False', logs.records[0].getMessage())

    async def test_human_join_and_leave_veto_receipt_through_sdk(self):
        async def change():
            self.attach_voice_parser()
            for room in (102, None):
                await self.live.event('VOICE_STATE_UPDATE', dict(
                    guild_id=1, user_id=13, channel_id=room, session_id='never-log-me'))
        with self.assertLogs('core.voice_probe_ipc', 'WARNING') as logs:
            await self.check_veto(change)
        self.assertEqual([r.getMessage() for r in logs.records], [
            f'Resident activation veto target={B} attempt=123.2 phase=publication joined=True disconnected=False'])

    async def test_disconnect_before_staging_is_distinct(self):
        await self.arm()
        self.monitor.dispatch('disconnect')
        with self.assertLogs('core.voice_probe_ipc', 'WARNING') as logs:
            with self.assertRaisesRegex(ValueError, 'expired voice observation'):
                await self.owner.install(packet(), supervised=True)
        self.assertEqual(self.owner.active, A)
        self.assertEqual([r.getMessage() for r in logs.records], [
            f'Resident activation veto target={B} attempt=123.2 phase=preparation joined=False disconnected=True'])

    async def test_disconnect_receipt_survives_resync(self):
        async def change():
            self.monitor.dispatch('disconnect')
            await self.live.connect()
        with self.assertLogs('core.voice_probe_ipc', 'WARNING') as logs:
            await self.check_veto(change)
        self.assertEqual([r.getMessage() for r in logs.records], [
            f'Resident activation veto target={B} attempt=123.2 phase=publication joined=False disconnected=True'])

    async def test_other_veto_does_not_reuse_old_events(self):
        self.monitor.dispatch('disconnect')
        await self.live.connect()
        async def change():
            guild = self.live.guild
            from types import SimpleNamespace
            here = SimpleNamespace(channel=guild.get_channel(101))
            absent = SimpleNamespace(channel=None)
            for member, before in ((guild.get_member(11), absent), (guild.get_member(12), here),
                                   (fixture().get_member(12), absent)):
                self.monitor.dispatch('voice_state_update', member, before, here)
            self.cog.voice_tick.failed.return_value = True
        with self.assertLogs('core.voice_probe_ipc', 'WARNING') as logs:
            await self.check_veto(change)
        self.assertIn('joined=False disconnected=False', logs.records[0].getMessage())

    async def test_diagnostic_failure_cannot_allow_publication(self):
        self.probe.activation_events = Mock(side_effect=RuntimeError('fixture'))
        await self.check_veto(self.join)

    async def test_join_during_preparation(self):
        await self.check_veto(self.join)

    async def test_join_and_leave_during_preparation(self):
        async def change():
            await self.join()
            self.live.guild._voice_states.clear()
            await self.live.event('VOICE_STATE_UPDATE', dict(guild_id=1, user_id=12, channel_id=None))
        await self.check_veto(change)

    async def test_tick_failure_before_publication(self):
        async def change():
            self.cog.voice_tick.failed.return_value = True
        await self.check_veto(change)

    async def test_unknown_projection_before_publication(self):
        async def change():
            self.live.client.get_cog = lambda _: None
        await self.check_veto(change)

    async def test_disconnect_during_preparation(self):
        async def change():
            self.monitor.dispatch('disconnect')
        await self.check_veto(change)

    async def test_full_resync_does_not_revive_worker(self):
        async def change():
            self.monitor.dispatch('disconnect')
            await self.live.connect()
        await self.check_veto(change)

    async def test_queued_frame_vetoes_publication(self):
        async def change():
            self.live.client.ws.socket._reader.feed_data('synthetic', 9)
        await self.check_veto(change)
