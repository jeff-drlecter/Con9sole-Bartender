"""Exercise the SDK's actual connect, receive, replay and re-identify loop offline."""
import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp
from discord.gateway import DiscordWebSocket, ReconnectWebSocket

from bot import Bot
from core.live_voice import LiveVoice
from core.voice_recovery import VoiceRecovery
from test_gateway_reader import fixture


class EndFixture(Exception):
    pass


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = await self.enterAsyncContext(Bot())
        self.bot._ready.set()  # Remains set during a real resume. Insufficient by itself.
        self.monitor = self.bot._voice_monitor = LiveVoice(self.bot, 1)
        self.sockets = []
        self.replayed = []
        self.states = []
        self.set_guild()

    def set_guild(self, *occupants):
        guild = self.guild = fixture(*occupants)
        self.bot._connection.user = guild.me
        self.bot._connection._guilds[1] = guild
        guild._state.http = SimpleNamespace(get_all_guild_channels=AsyncMock(return_value=[
            dict(id=c.id, type=c.type.value, guild_id=1, name="fixture",
                 position=0, bitrate=64000, user_limit=0) for c in guild.channels
        ]))

    def socket(self):
        transport = SimpleNamespace(closed=False)

        async def close(**kwargs):
            transport.closed = True

        transport.close = AsyncMock(side_effect=close)
        ws = DiscordWebSocket(transport, loop=asyncio.get_running_loop())
        ws.shard_id = None
        ws._max_heartbeat_timeout = 60
        ws._dispatch = self.bot.dispatch
        ws._discord_parsers = {
            "RESUMED": self.bot._connection.parse_resumed,
            "REPLAY_FIXTURE": lambda _: self.replayed.append(len(self.sockets)),
        }
        self.sockets.append(ws)
        return ws

    def frame(self, name, seq):
        data = {}
        if name == "READY":
            data = dict(session_id="offline", resume_gateway_url="wss://invalid.invalid")
        if name == "GUILD_CREATE":
            data = dict(id=1, channels=[dict(id=c.id, type=c.type.value) for c in self.guild.channels],
                        voice_states=[dict(user_id=i, channel_id=v.channel.id)
                                      for i, v in self.guild._voice_states.items()])
        return SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(
            dict(op=7 if name is None else 0, s=seq, t=name, d=data)))

    async def gateway(self, bot, **kwargs):
        ws = self.socket()
        index = len(self.sockets)
        if index == 1:
            frames = iter([("READY", 1), ("GUILD_CREATE", 2), (None, None)])
        elif index == 2:
            frames = iter([("REPLAY_FIXTURE", 3), ("RESUMED", 4)])
        else:
            self.set_guild(*self.occupants)
            frames = iter([("READY", 1), ("GUILD_CREATE", 2)])

        async def receive(**kw):
            if index != 1:
                self.states.append(await self.monitor.read_count())
            item = next(frames, None)
            if not item:
                raise EndFixture
            return self.frame(*item)

        async def answer(gid, **kw):
            await ws.received_message(json.dumps(dict(
                t="GUILD_MEMBERS_CHUNK", op=0, s=ws.sequence + 1,
                d=dict(guild_id=gid, nonce=kw["nonce"], chunk_index=0, chunk_count=1,
                       members=[dict(user=dict(id=10, bot=True))]))))

        ws.socket.receive = receive
        ws.request_chunks = answer
        return ws

    async def run_recovery(self, *occupants):
        self.occupants = occupants
        with patch.object(DiscordWebSocket, "from_client", side_effect=self.gateway) as open_ws:
            with self.assertRaises(EndFixture):
                await self.bot.connect()
        calls = [c.kwargs for c in open_ws.await_args_list]
        self.assertEqual([c.get("resume") for c in calls], [None, True, False])
        self.assertEqual(self.replayed, [2])
        self.assertEqual((calls[1]["session"], calls[1]["sequence"]), ("offline", 2))
        self.assertFalse(calls[2]["initial"])
        self.assertIsNone(calls[2]["session"])
        self.assertIsNone(calls[2]["sequence"])
        self.sockets[1].socket.close.assert_awaited_once_with(code=1000)
        self.assertNotIn("poll_event", vars(self.sockets[1]))
        self.assertEqual(self.states[:-1], [None] * 4)
        self.assertEqual(self.states[-1], len(occupants))

    async def test_replay_then_fresh_empty_snapshot(self):
        await self.run_recovery()

    async def test_new_humans_in_stage_and_afk_are_not_idle(self):
        await self.run_recovery((12, 102), (13, 103))

    async def test_disconnect_during_startup_cannot_publish_old_ready(self):
        await self.startup_replay(slow=False)

    async def test_disconnect_before_slow_resume_only_marks_fresh_ready(self):
        await self.startup_replay(slow=True)

    async def test_closed_socket_cannot_wake_ready_waiters_before_disconnect(self):
        await self.startup_replay(slow=True, slow_close=True)

    async def startup_replay(self, *, slow, slow_close=False):
        from cogs.member_entry import MemberEntryView
        self.bot.add_view(MemberEntryView(welcome=True))
        self.bot._ready.clear()
        self.occupants = ()
        state = self.bot._connection
        state.guild_ready_timeout = 0.01 if slow else 2
        published = []
        on_ready = self.bot.on_ready

        async def ready():
            published.append((len(self.sockets), self.bot.ws.open))
            await on_ready()

        def parse_ready(data):
            data.update(user=dict(id="10", username="fixture", bot=True,
                                  discriminator="0", avatar=None), guilds=[])
            state.parse_ready(data)
            old_tasks.append(state._ready_task)
            self.set_guild()

        async def gateway(bot, **kwargs):
            if slow and len(self.sockets) == 1:
                await asyncio.sleep(0.05)
                self.assertFalse(bot._reported_release_ready)
                self.assertFalse(bot.is_ready())
            if len(self.sockets) == 2:
                # At the SDK's IDENTIFY wait boundary the previous parser's
                # delayed ready must already be retired, even on fast resume.
                self.assertTrue(old_tasks[0].done())
                self.assertFalse(bot.is_ready())
                self.assertFalse(published)
                state.guild_ready_timeout = 0.01
            ws = await self.gateway(bot, **kwargs)
            ws._discord_parsers["READY"] = parse_ready
            if slow_close and len(self.sockets) == 1:
                async def closing(**kwargs):
                    ws.socket.closed = True
                    await asyncio.sleep(0.05)
                    self.assertFalse(bot.is_ready())
                    self.assertFalse(published)
                ws.socket.close = closing
            return ws

        old_tasks = []
        with (patch.object(DiscordWebSocket, "from_client", side_effect=gateway),
              self.assertLogs("con9sole-bartender") as logs,
              patch.object(self.bot, "on_ready", ready)):
            with self.assertRaises(EndFixture):
                await self.bot.connect()
            await asyncio.wait_for(self.bot.wait_until_ready(), 1)
            await asyncio.sleep(0)
        self.assertEqual(published, [(3, True)])
        self.assertEqual(sum("Release ready commit=" in line for line in logs.output), 1)

    async def test_no_recovery_on_disabled_probe_or_reconnect(self):
        for enabled in (False, True):
            self.sockets.clear()
            self.bot._voice_monitor = self.monitor if enabled else None
            with patch.object(DiscordWebSocket, "from_client", side_effect=self.gateway):
                with self.assertRaises(EndFixture):
                    await self.bot.connect(reconnect=not enabled)
            self.assertEqual(len(self.sockets), 2)
            self.sockets[1].socket.close.assert_not_awaited()

    async def test_no_loop_without_baseline_or_during_storm(self):
        recovery = self.bot._voice_recovery = VoiceRecovery()
        self.monitor.gap = "resumed_without_full_sync"
        for n in range(4):
            self.bot.ws = ws = self.socket()
            self.monitor.full_syncs = n
            self.assertTrue(recovery.prepare(self.bot, self.monitor))
            self.assertFalse(recovery.prepare(self.bot, self.monitor))
            with self.assertRaises(ReconnectWebSocket):
                await ws.poll_event()
            self.bot.ws = self.socket()
            self.assertFalse(recovery.prepare(self.bot, self.monitor))
        self.monitor.full_syncs += 1
        self.assertFalse(recovery.prepare(self.bot, self.monitor))
        pending = asyncio.create_task(asyncio.sleep(0))
        with patch.object(self.bot._connection, "_ready_task", pending):
            self.bot.dispatch("disconnect")
            await pending  # Throttled clients keep the SDK's ready path.
        recovery.attempts[0] -= 901
        self.monitor.gap = "resumed_without_full_sync"
        self.assertTrue(recovery.prepare(self.bot, self.monitor))

    async def test_shutdown_during_close_does_not_request_identify(self):
        self.bot.ws = ws = self.socket()
        recovery = self.bot._voice_recovery = VoiceRecovery()
        self.monitor.gap = "resumed_without_full_sync"
        self.assertTrue(recovery.prepare(self.bot, self.monitor))
        with patch.object(self.bot, "is_closed", side_effect=[False, True]):
            await ws.poll_event()
        self.assertNotIn("poll_event", vars(ws))

    async def test_incomplete_close_never_starts_a_second_connection(self):
        self.bot.ws = ws = self.socket()
        recovery = self.bot._voice_recovery = VoiceRecovery()
        self.monitor.gap = "resumed_without_full_sync"
        ws.socket.close = AsyncMock()
        self.assertTrue(recovery.prepare(self.bot, self.monitor))
        await ws.poll_event()
        self.assertTrue(ws.open)
        self.assertIsNone(await self.monitor.read_count())
        self.assertFalse(recovery.prepare(self.bot, self.monitor))
