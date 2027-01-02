"""Offline comparison through the same websocket dispatch as the deployed SDK."""
import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import discord
from aiohttp._websocket.reader import WebSocketDataQueue
from aiohttp.base_protocol import BaseProtocol
from discord.gateway import DiscordWebSocket

from core.live_voice import LiveVoice
from core.voice_probe_ipc import _Probe, pair_request
from test_gateway_reader import fixture


class LiveVoiceTests(unittest.IsolatedAsyncioTestCase):
    async def event(self, kind, data=None, step=1):
        ws = self.client.ws
        await ws.received_message(json.dumps({
            "t": kind, "op": 0, "s": (ws.sequence or 0) + step, "d": data or {},
        }))

    async def asyncSetUp(self):
        self.guild = fixture()
        self.client = SimpleNamespace(
            intents=discord.Intents.all(), user=self.guild.me, is_ready=lambda: True,
            is_closed=lambda: False, get_guild=lambda i: self.guild if i == 1 else None,
        )
        self.monitor = LiveVoice(self.client, 1)
        self.fetch = AsyncMock(side_effect=self.raw)
        self.query = AsyncMock(side_effect=self.answer)
        await self.connect()

    def raw(self, guild_id):
        return [dict(id=c.id, type=c.type.value, guild_id=guild_id, name='fixture',
                     position=0, bitrate=64000, user_limit=0) for c in self.guild.channels]

    async def connect(self):
        loop = asyncio.get_running_loop()
        reader = WebSocketDataQueue(BaseProtocol(loop), 65536, loop=loop)
        ws = DiscordWebSocket(SimpleNamespace(closed=False, _waiting=True, _closing=False,
                                              _reader=reader), loop=loop)
        ws.shard_id = None
        ws._discord_parsers = {}
        ws.request_chunks = self.query
        ws._dispatch = self.monitor.dispatch
        self.client.ws = ws
        await self.event('READY', dict(session_id='fixture', resume_gateway_url='wss://invalid.invalid'))
        await self.baseline()

    async def baseline(self, **override):
        self.guild._state.http = SimpleNamespace(get_all_guild_channels=self.fetch)
        data = dict(
            id=1, channels=[dict(type=c.type.value, id=c.id) for c in self.guild.channels],
            voice_states=[dict(user_id=i, channel_id=v.channel.id) for i, v in self.guild._voice_states.items()],
        )
        await self.event('GUILD_CREATE', data | override)

    async def answer(self, gid, **kwargs):
        await self.event('GUILD_MEMBERS_CHUNK', dict(guild_id=gid, nonce=kwargs['nonce'],
                         chunk_index=0, chunk_count=1, members=[dict(user=dict(id=10, bot=True))]))

    async def test_idle_counts_and_only_ask_for_bot(self):
        self.assertEqual(await self.monitor.read_count(), 0)
        self.query.assert_awaited_once_with(1, user_ids=[10], presences=False, limit=1,
                                            nonce=self.query.await_args.kwargs['nonce'])
        self.fetch.assert_awaited_once()
        self.assertFalse(self.client.ws._dispatch_listeners)

    async def test_paired_read_requires_idle_local_receiver(self):
        ws = self.client.ws
        reader = ws.socket._reader
        for obj, attr, value in ((ws.socket, '_waiting', False), (ws.socket, '_closing', True),
                                 (ws._decompressor, 'buffer', bytearray(b'partial')),
                                 (reader._protocol, '_reading_paused', True)):
            with patch.object(obj, attr, value):
                self.assertIsNone(self.monitor.current_revision())
        reader.feed_data('synthetic', 9)
        self.assertIsNone(self.monitor.current_revision())
        self.assertEqual(await reader.read(), 'synthetic')
        self.assertEqual(self.monitor.current_revision(), self.monitor.revision)
        reader.feed_eof()
        self.assertIsNone(self.monitor.current_revision())

    def use_member_parser(self):
        self.guild.get_member(12).joined_at = discord.utils.parse_time('2026-01-01T00:00:00+00:00')
        state = self.guild._state
        state._get_guild = self.client.get_guild
        state.dispatch = self.monitor.dispatch
        self.client.ws._discord_parsers['GUILD_MEMBER_UPDATE'] = (
            lambda data: discord.state.ConnectionState.parse_guild_member_update(state, data))

    async def nickname(self, uid=12, omit=None, **changes):
        user = dict(id=str(uid), username='fixture', discriminator='0', avatar=None, bot=uid in (10, 11))
        data = dict(guild_id='1', user=user, roles=[], flags=0, nick='fixture', avatar=None,
                    joined_at='2026-01-01T00:00:00+00:00') | changes
        if omit:
            del data[omit]
        await self.event('GUILD_MEMBER_UPDATE', data)

    async def test_nickname_during_inventory_does_not_drop_empty_sample(self):
        self.use_member_parser()
        revision = self.monitor.current_revision()

        async def fetch(gid):
            await self.nickname()
            return self.raw(gid)

        self.fetch.side_effect = fetch
        self.assertEqual(await self.monitor.read_count(), 0)
        self.assertEqual(self.guild.get_member(12).nick, 'fixture')
        self.assertEqual(self.monitor.current_revision(), revision)
        self.fetch.assert_awaited_once()
        self.query.assert_awaited_once()

    async def test_uncertain_or_relevant_members_still_stop_inventory(self):
        for case, uid, changes in (
            ('self', 10, {}), ('bot', 11, {}), ('stage', 12, {}), ('voice', 12, {}),
            ('unknown', 99, {}), ('screening', 12, {'pending': True}),
            ('missing_parser', 12, {}), ('foreign', 12, {'guild_id': '2'}),
            ('permissions', 12, {'roles': ['42']}),
            ('rejoined', 12, {'joined_at': '2026-02-01T00:00:00+00:00'}),
            ('missing_join', 12, {'omit': 'joined_at'}), ('missing_flags', 12, {'omit': 'flags'}),
            ('bad_flags', 12, {'flags': False}), ('bad_screening', 12, {'pending': 0}),
            ('muted', 12, {'mute': True}), ('deaf', 12, {'deaf': True}),
        ):
            with self.subTest(case=case):
                room = {'stage': 102, 'voice': 101}.get(case)
                self.guild = fixture((12, room)) if room else fixture()
                self.client.user = self.guild.me
                await self.connect()
                if case != 'missing_parser':
                    self.use_member_parser()

                async def fetch(gid):
                    await self.nickname(uid, **changes)
                    return self.raw(gid)

                self.fetch.side_effect = fetch
                with self.assertLogs('core.live_voice') as log:
                    self.assertIsNone(await self.monitor.read_count())
                self.assertEqual(log.output, ['WARNING:core.live_voice:Voice coverage unknown at scope_revision'])
                self.query.assert_not_awaited()

    async def test_pending_parser_is_not_a_sample_or_a_skippable_frame(self):
        self.monitor.dispatch('socket_event_type', 'GUILD_MEMBER_UPDATE')
        self.assertIsNone(self.monitor.current_revision())
        self.assertIsNone(await self.monitor.read_count())
        await self.event('PRESENCE_UPDATE')
        self.assertIsNone(self.monitor.baseline)

    async def test_http_scope_diagnostics_do_not_retry_or_disclose_data(self):
        for attr, value, category in (('is_ratelimited', lambda: True, 'scope_rate_limit'),
                                      ('sequence', 555, 'scope_sequence')):
            await self.connect()
            self.fetch.reset_mock()

            async def fetch(gid):
                setattr(self.client.ws, attr, value)
                return self.raw(gid)

            self.fetch.side_effect = fetch
            with self.assertLogs('core.live_voice') as log:
                self.assertIsNone(await self.monitor.read_count())
            self.assertEqual(log.output, ['WARNING:core.live_voice:Voice coverage unknown at ' + category])
            self.fetch.assert_awaited_once()
            self.query.assert_not_awaited()

    async def test_release_pair_not_just_two_empty_samples(self):
        for case in ('stable', 'nickname', 'member_role', 'join_leave', 'role', 'disconnect',
                     'resync', 'pending', 'gap', 'replaced'):
            with self.subTest(case=case):
                await self.connect()
                monitor = self.monitor
                probe = _Probe(monitor.read_count, 'a'*40, 'abc', monitor.current_revision)
                context = ('b'*40, 'a'*40, 'abc', '123.1', 'c'*32)
                first = pair_request('preflight', *context, 'd'*32)
                last = pair_request('after-backup', *context, 'e'*32)
                self.assertEqual(await probe.sample(first), 0)
                wait = asyncio.create_task(probe.sample(pair_request('manual', *context, 'f'*32)))
                await asyncio.sleep(0)
                item = probe.pending_manual()
                self.assertTrue(probe.confirm_manual(item, item.opened))
                self.assertEqual(await wait, 0)
                if case in ('nickname', 'member_role'):
                    self.use_member_parser()
                    await self.nickname(roles=['42'] if case == 'member_role' else [])
                if case == 'join_leave':
                    self.guild._voice_states.update(fixture((12, 101))._voice_states)
                    await self.event('VOICE_STATE_UPDATE', dict(guild_id=1, user_id=12, channel_id=101))
                    self.guild._voice_states.clear()
                    await self.event('VOICE_STATE_UPDATE', dict(guild_id=1, user_id=12, channel_id=None))
                if case == 'role':
                    await self.event('GUILD_ROLE_UPDATE', dict(guild_id=1))
                if case in ('disconnect', 'resync'):
                    monitor.dispatch('disconnect')
                    if case == 'resync':
                        await self.connect()
                if case == 'pending':
                    monitor.pending = ('test', asyncio.get_running_loop().create_future())
                if case == 'gap':
                    await self.event('PRESENCE_UPDATE', step=2)
                if case == 'replaced':
                    probe = _Probe(monitor.read_count, 'a'*40, 'abc', monitor.current_revision)
                self.assertEqual(await probe.sample(last), 0 if case in ('stable', 'nickname') else None)
                self.assertIsNone(await probe.sample(last))
                monitor.pending = None

    async def test_afk_stage_deaf_and_bots(self):
        self.guild = fixture((11, 101), (12, 101), (13, 102), (14, 103))
        await self.baseline()
        self.assertEqual(await self.monitor.read_count(), 3)
        self.assertIsNone(await self.invalid_after('GUILD_DELETE', {'id':1}))

    async def invalid_after(self, event, payload):
        await self.event(event, payload)
        return await self.monitor.read_count()

    async def test_disconnect_resume_and_new_identify(self):
        waiting = asyncio.Event()

        async def wait_for_disconnect(gid, **kwargs):
            waiting.set()

        self.query.side_effect = wait_for_disconnect
        old_read = asyncio.create_task(self.monitor.read_count())
        await asyncio.wait_for(waiting.wait(), 1)
        self.monitor.dispatch("disconnect")
        self.assertIsNone(await asyncio.wait_for(old_read, 1))
        self.query.side_effect = self.answer
        self.assertIsNone(await self.monitor.read_count())
        await self.event('RESUMED')
        await self.baseline()
        self.assertIsNone(await self.monitor.read_count())
        await self.connect()
        self.assertEqual(await self.monitor.read_count(), 0)

    async def test_only_static_failure_categories_no_payload_or_counts(self):
        with self.assertNoLogs("core.live_voice"):
            self.assertEqual(await self.monitor.read_count(), 0)
        with self.assertLogs("core.live_voice") as logged:
            self.fetch.side_effect = ValueError("private fixture")
            self.assertIsNone(await self.monitor.read_count())
            await self.baseline(channels=[dict(id=101, type=2, flags=1<<17, name='private fixture')])
            self.assertIsNone(await self.monitor.read_count())
            self.monitor.dispatch('disconnect')
            self.assertIsNone(await self.monitor.read_count())
            await self.event('RESUMED')
            self.assertIsNone(await self.monitor.read_count())
        self.assertEqual(logged.output, [
            'WARNING:core.live_voice:Voice coverage unknown at ' + category for category in
            ('http_unavailable', 'obfuscated_inventory', 'disconnect', 'resumed_without_full_sync')
        ])

    async def test_partial_inventory_is_not_idle(self):
        await self.baseline(channels=[dict(id=101, type=2)])
        self.assertIsNone(await self.monitor.read_count())
        await self.baseline()
        self.fetch.side_effect = lambda gid: [r for r in self.raw(gid) if r['type'] == 2]
        self.assertIsNone(await self.monitor.read_count())
        self.fetch.side_effect = self.raw
        self.assertIsNone(await self.monitor.read_count())
        await self.baseline()
        self.fetch.side_effect = TimeoutError
        self.assertIsNone(await self.monitor.read_count())

    async def test_http_hidden_or_unknown_needs_full_sync(self):
        for extra in ({'flags': 1 << 17}, {'type': 200}, {'guild_id': 2}):
            def masked(gid):
                return [r | extra if r['type'] == 13 else r for r in self.raw(gid)]
            self.fetch.side_effect = masked
            self.assertIsNone(await self.monitor.read_count())
            self.fetch.side_effect = self.raw
            self.assertIsNone(await self.monitor.read_count())
            await self.baseline()
            self.assertEqual(await self.monitor.read_count(), 0)

    async def test_guild_scoped_inventory_with_optional_guild_field(self):
        self.guild = fixture((12, 102))
        await self.baseline()
        def scoped(gid):
            rows = self.raw(gid)
            for row in rows:
                del row['guild_id']
                row['id'] = str(row['id'])
            return rows
        self.fetch.side_effect = scoped
        self.assertEqual(await self.monitor.read_count(), 1)
        self.fetch.assert_awaited_once_with(1)
        self.guild = fixture()
        await self.baseline()
        self.assertEqual(await self.monitor.read_count(), 0)
        for change in ({'id': '404'}, {'type': 13}, {'type': 1}, {'type': 100},
                       {'guild_id': None}, {'guild_id': '2'}, {'guild_id': True},
                       {'id': 101.9}, {'flags': 1 << 17}):
            def bad(gid):
                rows = scoped(gid)
                next(r for r in rows if r['id'] == '101').update(change)
                return rows
            self.fetch.side_effect = bad
            self.assertIsNone(await self.monitor.read_count(), change)
            self.fetch.side_effect = scoped
            self.assertIsNone(await self.monitor.read_count())
            await self.baseline()
        outsider = fixture().get_channel(101)
        with patch.object(discord.Guild, 'get_channel', return_value=outsider):
            self.assertIsNone(await self.monitor.read_count())
        self.assertIsNone(await self.monitor.read_count())

    async def test_inventory_diagnostic_excludes_invalid_values(self):
        self.fetch.side_effect = lambda gid: [{'id': 'private fixture'}]
        with self.assertLogs('core.live_voice') as captured:
            self.assertIsNone(await self.monitor.read_count())
        self.assertEqual(captured.output, ['WARNING:core.live_voice:Voice coverage unknown at http_id'])

    async def test_server_home_is_not_a_voice_room(self):
        raw_home = dict(id='404', type=20, flags=0)
        for occupants, expected in [((), 0), (((12, 102),), 1), (((12, 101), (13, 103)), 2)]:
            self.guild = fixture(*occupants)
            await self.baseline(channels=self.raw(1) + [raw_home])
            self.fetch.side_effect = lambda gid: [raw_home | dict(guild_id=str(gid))] + self.raw(gid)
            self.assertEqual(await self.monitor.read_count(), expected)
        await self.event('CHANNEL_UPDATE', raw_home | dict(guild_id='1', type=0))
        self.assertIsNone(await self.monitor.read_count())

    async def test_unconfirmed_home_or_other_unknown_types_never_count_as_empty(self):
        home = dict(id=404, type=20, guild_id=1, flags=0)
        for bad in ([], [home, home], [home, home | dict(id=405)],
                    [home | dict(id=405)], [home | dict(id=101)], [home | dict(type=21)],
                    [home | dict(flags=1 << 17)], [home | dict(guild_id=2)],
                    [home | dict(user_limit=2)], [home | dict(bitrate=64000)]):
            for initial, http in ((bad, [home]), ([home], bad), (bad, bad)):
                if initial == http and (not bad or bad == [home | dict(id=405)]):
                    continue
                await self.connect()
                await self.baseline(channels=self.raw(1) + initial)
                self.fetch.side_effect = lambda gid: self.raw(gid) + http
                self.assertIsNone(await self.monitor.read_count(), (initial, http))
        await self.connect()
        await self.baseline(channels=self.raw(1) + [home])
        self.fetch.side_effect = lambda gid: self.raw(gid) + [dict(id=404, type=20)]
        self.assertIsNone(await self.monitor.read_count())

    async def test_home_changes_even_when_event_omits_or_conflicts_with_guild(self):
        home = dict(id=404, type=20, guild_id=1, flags=0)
        channel_rows = self.raw(1) + [home]
        self.fetch.side_effect = lambda gid: channel_rows
        for event, change in [('CHANNEL_UPDATE', dict(id='404', type=20)),
                              ('CHANNEL_UPDATE', dict(id='404', type=21)),
                              ('CHANNEL_DELETE', dict(id=404, type=20)),
                              ('CHANNEL_DELETE', dict(id=404, type=20, guild_id=2)),
                              ('STAGE_INSTANCE_CREATE', dict(channel_id='404', guild_id=1)),
                              ('STAGE_INSTANCE_UPDATE', dict(channel_id=404))]:
            await self.baseline(channels=channel_rows)
            self.assertEqual(await self.monitor.read_count(), 0)
            self.assertIsNone(await self.invalid_after(event, change))
        await self.baseline(channels=channel_rows, stage_instances=[dict(channel_id='404')])
        self.assertIsNone(await self.monitor.read_count())

    async def test_lost_then_restored_permission_needs_sync(self):
        for name in ('CHANNEL_UPDATE', 'GUILD_MEMBER_UPDATE', 'GUILD_ROLE_UPDATE'):
            with patch.object(discord.StageChannel, 'permissions_for', return_value=discord.Permissions.none()):
                await self.event(name, dict(guild_id=1, user={'id': 10}, type=13))
            self.assertIsNone(await self.monitor.read_count())
            await self.connect()
            self.assertEqual(await self.monitor.read_count(), 0)

    async def test_obfuscated_stage_and_unresolved_state(self):
        await self.baseline(channels=[dict(type=c.type.value, id=c.id, flags=1<<17) for c in self.guild.channels])
        self.assertIsNone(await self.monitor.read_count())
        await self.connect()
        self.assertIsNone(await self.invalid_after("VOICE_STATE_UPDATE",
                                                  dict(guild_id=1, user_id=12, channel_id=404)))
        await self.connect()
        self.assertIsNone(await self.invalid_after('CHANNEL_UPDATE', dict(guild_id=1, type=13, flags=1<<17)))

    async def test_gateway_gap_at_or_before_response(self):
        await self.event('PRESENCE_UPDATE', step=2)
        self.assertIsNone(await self.monitor.read_count())
        await self.connect()

        async def missing(gid, **kwargs):
            await self.event('GUILD_MEMBERS_CHUNK', step=2)
            await self.answer(gid, **kwargs)

        self.query.side_effect = missing
        self.assertIsNone(await self.monitor.read_count())
        self.query.side_effect = self.answer
        await self.event('PRESENCE_UPDATE')
        self.assertIsNone(await self.monitor.read_count())

    async def test_changed_during_sample_even_if_final_count_same(self):
        for kind in ('GUILD_ROLE_UPDATE', 'CHANNEL_CREATE', 'CHANNEL_DELETE', 'GUILD_MEMBER_UPDATE',
                     'GUILD_UPDATE', 'VOICE_STATE_UPDATE', 'STAGE_INSTANCE_CREATE'):
            async def change(gid, **kwargs):
                if kind == 'VOICE_STATE_UPDATE':
                    self.guild._voice_states.update(fixture((12, 101))._voice_states)
                    await self.event(kind, dict(guild_id=1, user_id=12, channel_id=101))
                    self.guild._voice_states.clear()
                    await self.event(kind, dict(guild_id=1, user_id=12, channel_id=None))
                else:
                    await self.event(kind, dict(guild_id=1, id=1, type=2, user={'id': 12}))
                await self.answer(gid, **kwargs)

            self.query.side_effect = change
            self.assertIsNone(await self.monitor.read_count(), kind)
            self.query.side_effect = self.answer
            self.assertEqual(await self.monitor.read_count(), 0)

    async def test_stale_wrong_or_missing_response(self):
        for uid in (10, 12):
            async def wrong(gid, **kwargs):
                await self.event('GUILD_MEMBERS_CHUNK', dict(guild_id=gid, nonce=kwargs['nonce'],
                                 chunk_index=0, chunk_count=1, members=[dict(user=dict(id=uid, bot=False))]))
            self.query.side_effect = wrong
            self.assertIsNone(await self.monitor.read_count())
        self.query.side_effect = self.answer
        with patch("core.live_voice.time", SimpleNamespace(monotonic=iter([0, 3]).__next__)):
            self.assertIsNone(await self.monitor.read_count())
        self.client.ws.socket.closed = True
        self.assertIsNone(await self.monitor.read_count())

    async def test_late_nonce_and_cancel_do_not_leak_or_satisfy_another_request(self):
        waiting = asyncio.Event()

        async def late(gid, **kwargs):
            await self.answer(gid, nonce='previous')
            waiting.set()

        self.query.side_effect = late
        task = asyncio.create_task(self.monitor.read_count())
        await asyncio.wait_for(waiting.wait(), 1)
        self.assertFalse(task.done())
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIsNone(self.monitor.pending)
        self.query.side_effect = self.answer
        self.assertEqual(await self.monitor.read_count(), 0)
