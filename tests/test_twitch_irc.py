from __future__ import annotations

import asyncio
import unittest
from contextlib import asynccontextmanager
from json import dumps
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
from cogs import twitch_relay
from core import twitch_irc
from core.twitch_irc import ChatMessage, TwitchIRC

_CONFIG = [{"twitch_channel": "Stream", "discord_channel_id": 30}]
_LOGIN = ":tmi.twitch.tv 001 bartender :Welcome, GLHF!"
_ROOM = "@room-id=42 :tmi.twitch.tv ROOMSTATE #stream"


class FakeSocket:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.sent = []
        self.on_send = None

    def feed(self, *lines):
        self.incoming.put_nowait(aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, "\r\n".join(lines), ""))

    async def receive(self):
        return await self.incoming.get()

    async def send_str(self, line):
        self.sent.append(line)
        if self.on_send:
            await self.on_send(line)


class FakeSession:
    def __init__(self, sockets=(), payloads=()):
        self.sockets = iter(sockets)
        self.payloads = iter(payloads)
        self.active = self.peak_active = 0
        self.requests = []
        self.upgrades = []
        self.closed = False
        self.middleware = None

    def factory(self, **kwargs):
        self.middleware, = kwargs["middlewares"]
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        self.closed = True

    @asynccontextmanager
    async def request(self, method, url, *, headers, json):
        request = SimpleNamespace(headers=dict(headers))

        async def respond(request):
            self.requests.append((method, url, request.headers, json))
            payload = next(self.payloads)
            status, data = payload if isinstance(payload, tuple) else (200, payload)
            return SimpleNamespace(
                status=status, headers={"Content-Type": "application/json"},
                text=AsyncMock(return_value=dumps(data)), release=Mock(),
            )

        yield await self.middleware(request, respond)

    @asynccontextmanager
    async def ws_connect(self, url, **kwargs):
        self.upgrades.append((url, kwargs))
        socket = next(self.sockets)
        self.active += 1
        self.peak_active = max(self.active, self.peak_active)
        try:
            yield socket
        finally:
            self.active -= 1


def token_payload(**fields):
    return {
        "client_id": "offline-client",
        "login": "Bartender",
        "user_id": "12",
        "scopes": ["chat:read", "chat:edit"],
        "expires_in": 3600,
    } | fields


async def until(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(0)


class TwitchIRCTests(unittest.IsolatedAsyncioTestCase):
    async def test_cog_relays_both_directions_through_twitchio_3_and_websocket(self):
        destination = SimpleNamespace(send=AsyncMock())
        socket = FakeSocket()
        fake = FakeSession([socket], [token_payload()])
        with (
            patch.object(twitch_relay, "RELAY_CONFIG", _CONFIG),
            patch.object(twitch_relay, "BOT_OAUTH", "oauth:offline-token"),
            patch.object(twitch_relay, "_safe_get_messageable_channel", AsyncMock(return_value=destination)),
            patch.object(twitch_irc.aiohttp, "ClientSession", side_effect=fake.factory),
            patch.dict(twitch_relay._recent_td, {}, clear=True),
            patch.dict(twitch_relay._recent_tw_ids, {}, clear=True),
        ):
            relay = twitch_relay.TwitchRelay(object())
            await relay.cog_load()
            try:
                await until(lambda: len(socket.sent) == 3)
                self.assertEqual(socket.sent, [
                    "CAP REQ :twitch.tv/membership twitch.tv/tags twitch.tv/commands\r\n",
                    "PASS oauth:offline-token\r\n",
                    "NICK bartender\r\n",
                ])
                socket.feed(_LOGIN)
                await until(lambda: len(socket.sent) == 4)
                self.assertEqual(socket.sent[-1], "JOIN #stream\r\n")
                socket.feed(
                    "PING :tmi.twitch.tv", _ROOM,
                    r"@id=event;display-name=Co\sol\:\sName :viewer!viewer@tmi.twitch.tv PRIVMSG #stream :嘿🎮 @everyone",
                    "@id=event :viewer!viewer@tmi.twitch.tv PRIVMSG #stream :repeat",
                    "@id=other :bartender!bartender@tmi.twitch.tv PRIVMSG #stream :bot echo",
                    "@id=loop :viewer!viewer@tmi.twitch.tv PRIVMSG #stream :[Discord] loop",
                    "@id=unmapped :viewer!viewer@tmi.twitch.tv PRIVMSG #private :ignored",
                    "invalid-data",
                )
                await until(lambda: destination.send.await_count == 1 and relay.twitch._incoming.empty())
                self.assertIn("PONG :tmi.twitch.tv\r\n", socket.sent)
                destination.send.assert_awaited_once()
                args, kwargs = destination.send.await_args
                self.assertEqual(args, ("[Twitch] Co ol; Name: 嘿🎮 @everyone",))
                self.assertEqual(kwargs["allowed_mentions"].to_dict(), {"parse": []})

                message = SimpleNamespace(
                    author=SimpleNamespace(bot=False, name="player\r\nPONG"),
                    guild=object(), channel=SimpleNamespace(id=30),
                    content="廣東話🎮\r\nJOIN #elsewhere\x00",
                )
                await relay._discord_to_twitch(message)
                message.content = "[Twitch] skip loop"
                await relay._discord_to_twitch(message)
                self.assertEqual(socket.sent[5:], [
                    "PRIVMSG #stream :[Discord] player PONG: 廣東話🎮 JOIN #elsewhere\r\n",
                ])
            finally:
                await relay.cog_unload()
        self.assertEqual(fake.peak_active, 1)
        self.assertTrue(fake.closed)
        self.assertEqual(fake.active, 0)
        self.assertEqual(fake.upgrades[0][0], "wss://irc-ws.chat.twitch.tv:443")
        self.assertEqual(fake.requests, [(
            "GET", "https://id.twitch.tv/oauth2/validate",
            {
                "Authorization": "OAuth offline-token", "Accept": "application/json",
                "User-Agent": fake.requests[0][2]["User-Agent"],
            }, None,
        )])

    async def test_reconnect_drops_old_queue_and_part_rejects_outbound(self):
        first, replacement = FakeSocket(), FakeSocket()
        fake = FakeSession([first, replacement], [token_payload(), token_payload()])
        with (
            patch.object(twitch_irc.aiohttp, "ClientSession", side_effect=fake.factory),
            patch.object(twitch_irc, "_MIN_RETRY", 0.001),
            patch.object(twitch_irc, "_JOIN_INTERVAL", 0.001),
        ):
            client = TwitchIRC("offline-token", ["stream"], AsyncMock())
            client.start()
            try:
                await until(lambda: len(first.sent) == 3)
                first.feed(_LOGIN, _ROOM)
                await until(lambda: "stream" in client._joined)
                entered = asyncio.Event()
                release = asyncio.Event()

                async def fail_with_uncertain_delivery(line):
                    if line.startswith("PRIVMSG "):
                        entered.set()
                        await release.wait()
                        raise ConnectionResetError

                first.on_send = fail_with_uncertain_delivery
                sending = asyncio.create_task(client.send("stream", ["first", "unattempted"]))
                await asyncio.wait_for(entered.wait(), 1)
                queued = asyncio.create_task(client.send("stream", ["queued"]))
                await until(lambda: client._pending == 2)
                first.feed(":tmi.twitch.tv RECONNECT")
                await until(lambda: len(replacement.sent) == 3)
                replacement.feed(_LOGIN, _ROOM)
                await until(lambda: "stream" in client._joined)
                release.set()
                self.assertFalse(await sending)
                self.assertFalse(await queued)
                self.assertEqual(fake.peak_active, 1)
                self.assertEqual(sum(line.startswith("PRIVMSG ") for line in first.sent), 1)
                self.assertFalse(any(line.startswith("PRIVMSG ") for line in replacement.sent))

                replacement.feed(":bartender!bartender@tmi.twitch.tv PART #stream")
                await until(lambda: not client._joined)
                self.assertFalse(await client.send("stream", ["after part"]))
                self.assertFalse(await client.send("stream\r\nJOIN #private", ["forged"]))
            finally:
                await client.close()

    async def test_invalid_token_and_twitch_auth_notice_do_not_retry_or_log_token(self):
        socket = FakeSocket()
        invalid = FakeSession(payloads=[token_payload(scopes=["chat:read"])])
        refused = FakeSession([socket], [token_payload()])
        for fake in (invalid, refused):
            with (
                self.subTest(fake=fake),
                patch.object(twitch_irc.aiohttp, "ClientSession", side_effect=fake.factory),
                self.assertLogs("twitch-relay", level="ERROR") as logs,
            ):
                client = TwitchIRC("offline-secret", ["stream"], AsyncMock())
                client.start()
                if fake is refused:
                    await until(lambda: len(socket.sent) == 3)
                    socket.feed(":tmi.twitch.tv NOTICE * :Login authentication failed")
                await asyncio.wait_for(client._task, 1)
                self.assertNotIn("offline-secret", "\n".join(logs.output))
                self.assertTrue(fake.closed)
                self.assertEqual(len(fake.requests), 1)
        self.assertEqual(invalid.upgrades, [])
        self.assertEqual(len(refused.upgrades), 1)

    async def test_malformed_response_and_429_back_off_before_connecting(self):
        socket = FakeSocket()
        fake = FakeSession([socket], [(429, {"message": "slow down"}), {}, token_payload()])
        with (
            patch.object(twitch_irc.aiohttp, "ClientSession", side_effect=fake.factory),
            patch.object(twitch_irc, "_MIN_RETRY", 0.001),
            patch.object(twitch_irc, "_MAX_RETRY", 0.01),
            self.assertLogs("twitch-relay", level="WARNING") as logs,
        ):
            client = TwitchIRC("offline-token", ["stream"], AsyncMock())
            client.start()
            try:
                await until(lambda: len(socket.sent) == 3)
                self.assertEqual(len(fake.requests), 3)
                self.assertEqual(len(fake.upgrades), 1)
                self.assertIn("HTTP 429", logs.output[0])
            finally:
                await client.close()

    async def test_handshake_timeout_closes_socket_and_reconnects(self):
        silent, replacement = FakeSocket(), FakeSocket()
        fake = FakeSession([silent, replacement], [token_payload(), token_payload()])
        with (
            patch.object(twitch_irc.aiohttp, "ClientSession", side_effect=fake.factory),
            patch.object(twitch_irc, "_MIN_RETRY", 0.001),
            patch.object(twitch_irc, "_IO_TIMEOUT", 0.01),
        ):
            client = TwitchIRC("offline-token", ["stream"], AsyncMock())
            client.start()
            try:
                await until(lambda: len(replacement.sent) == 3)
                replacement.feed(_LOGIN, _ROOM)
                await until(lambda: "stream" in client._joined)
                self.assertEqual(fake.peak_active, 1)
            finally:
                await client.close()

    async def test_revalidates_token_during_open_connection_and_closes_on_rejection(self):
        socket = FakeSocket()
        fake = FakeSession([socket], [token_payload(), (401, {"message": "unauthorized"})])
        with (
            patch.object(twitch_irc.aiohttp, "ClientSession", side_effect=fake.factory),
            patch.object(twitch_irc, "_REVALIDATE_INTERVAL", 0.01),
            self.assertLogs("twitch-relay", level="ERROR"),
        ):
            client = TwitchIRC("offline-token", ["stream"], AsyncMock())
            client.start()
            await until(lambda: len(socket.sent) == 3)
            socket.feed(_LOGIN, _ROOM)
            await asyncio.wait_for(client._task, 1)
        self.assertEqual(len(fake.requests), 2)
        self.assertEqual(len(fake.upgrades), 1)
        self.assertTrue(fake.closed)

    async def test_inbound_queue_keeps_pong_responsive_when_discord_is_blocked(self):
        socket = FakeSocket()
        fake = FakeSession([socket], [token_payload()])
        release = asyncio.Event()

        async def deliver(_):
            await release.wait()

        with (
            patch.object(twitch_irc.aiohttp, "ClientSession", side_effect=fake.factory),
            patch.object(twitch_irc, "_QUEUE_LIMIT", 1),
            self.assertLogs("twitch-relay", level="WARNING") as logs,
        ):
            client = TwitchIRC("offline-token", ["stream"], deliver)
            client.start()
            try:
                await until(lambda: len(socket.sent) == 3)
                socket.feed(
                    _LOGIN, _ROOM,
                    ":viewer!viewer@tmi.twitch.tv PRIVMSG #stream :first",
                    ":viewer!viewer@tmi.twitch.tv PRIVMSG #stream :overflow",
                    "PING :keep-alive",
                )
                await until(lambda: "PONG :keep-alive\r\n" in socket.sent)
                self.assertEqual(len(logs.records), 1)
                self.assertIn("queue full", logs.output[0])
            finally:
                await client.close()

    async def test_outbound_queue_is_bounded_and_paced(self):
        socket = FakeSocket()
        fake = FakeSession([socket], [token_payload()])
        sent_at = []

        async def on_send(line):
            if line.startswith("PRIVMSG "):
                sent_at.append(asyncio.get_running_loop().time())

        with (
            patch.object(twitch_irc.aiohttp, "ClientSession", side_effect=fake.factory),
            patch.object(twitch_irc, "_QUEUE_LIMIT", 1),
            patch.object(twitch_irc, "_SEND_INTERVAL", 0.02),
        ):
            client = TwitchIRC("offline-token", ["stream"], AsyncMock())
            client.start()
            try:
                await until(lambda: len(socket.sent) == 3)
                socket.feed(_LOGIN, _ROOM)
                await until(lambda: "stream" in client._joined)
                socket.on_send = on_send
                pending = asyncio.create_task(client.send("stream", ["a", "b"]))
                await until(lambda: client._pending == 1)
                self.assertFalse(await client.send("stream", ["overflow"]))
                self.assertTrue(await pending)
                self.assertEqual(len(sent_at), 2)
                self.assertGreaterEqual(sent_at[1] - sent_at[0], 0.018)
            finally:
                await client.close()

    async def test_redirect_is_rejected_before_client_can_follow_location(self):
        request = SimpleNamespace(headers={"Client-ID": "", "Authorization": "OAuth offline-token"})
        response = SimpleNamespace(status=302, release=Mock())
        handle = AsyncMock(return_value=response)
        with self.assertRaises(twitch_irc._ProtocolError):
            await twitch_irc._protect_twitch_request(request, handle)
        handle.assert_awaited_once_with(request)
        response.release.assert_called_once()
        self.assertNotIn("Client-ID", request.headers)

    async def test_ambiguous_and_malformed_mappings_are_disabled_in_both_directions(self):
        config = [
            {"twitch_channel": None, "discord_channel_id": 1},
            {"twitch_channel": "invalidbool", "discord_channel_id": True},
            {"twitch_channel": "invalidfloat", "discord_channel_id": 15.1},
            {"twitch_channel": "invalid\r\nJOIN #private", "discord_channel_id": 2},
            {"twitch_channel": "First", "discord_channel_id": 3},
            {"twitch_channel": "Second", "discord_channel_id": "3"},
            {"twitch_channel": "Third", "discord_channel_id": 4},
            {"twitch_channel": "third", "discord_channel_id": 5},
            {"twitch_channel": "Valid", "discord_channel_id": "6"},
            {"twitch_channel": "valid", "discord_channel_id": 6},
        ]
        with (
            patch.object(twitch_relay, "RELAY_CONFIG", config),
            self.assertLogs("twitch-relay", level="WARNING"),
        ):
            relay = twitch_relay.TwitchRelay(object())
        self.assertEqual(relay.t2d_map, {"valid": 6})
        self.assertEqual(relay.d2t_map, {6: "valid"})

    async def test_discord_failure_without_destination_can_retry_but_uncertain_send_cannot(self):
        destination = SimpleNamespace(send=AsyncMock(side_effect=TimeoutError))
        get_channel = AsyncMock(side_effect=[None, destination])
        event = ChatMessage("stream", "viewer", "Viewer", "message", "event")
        with (
            patch.object(twitch_relay, "RELAY_CONFIG", _CONFIG),
            patch.object(twitch_relay, "_safe_get_messageable_channel", get_channel),
            patch.dict(twitch_relay._recent_td, {}, clear=True),
            patch.dict(twitch_relay._recent_tw_ids, {}, clear=True),
            self.assertLogs("twitch-relay", level="WARNING"),
        ):
            relay = twitch_relay.TwitchRelay(object())
            await relay._twitch_to_discord(event)
            with self.assertRaises(TimeoutError):
                await relay._twitch_to_discord(event)
            await relay._twitch_to_discord(event)
        self.assertEqual(get_channel.await_count, 2)
        destination.send.assert_awaited_once()

    async def test_join_retry_is_bounded_and_only_for_unconfirmed_channels(self):
        socket = FakeSocket()
        fake = FakeSession([socket], [token_payload()])
        client = TwitchIRC("fixture", ["ok", "late", "lost", "denied"], AsyncMock())

        async def respond(line):
            if line.startswith("JOIN #ok"):
                socket.feed(":tmi.twitch.tv ROOMSTATE #ok")
            elif line.startswith("JOIN #denied"):
                socket.feed("@msg-id=msg_banned :tmi.twitch.tv NOTICE #denied :Rejected")
            elif line.startswith("JOIN #late") and socket.sent.count(line) == 2:
                socket.feed(":bartender!bot@host JOIN #late")

        socket.on_send = respond
        with (
            patch.object(twitch_irc.aiohttp, "ClientSession", side_effect=fake.factory),
            patch.object(twitch_irc, "_JOIN_INTERVAL", 0),
            patch.object(twitch_irc, "_JOIN_WAITS", (0.01, 0.02, 0.04)),
            self.assertLogs("twitch-relay", level="WARNING") as logs,
        ):
            client.start()
            try:
                socket.feed(_LOGIN)
                await until(lambda: any("unconfirmed" in line for line in logs.output))
                self.assertEqual(client._joined, {"ok", "late"})
                self.assertEqual(socket.sent.count("JOIN #ok\r\n"), 1)
                self.assertEqual(socket.sent.count("JOIN #denied\r\n"), 1)
                self.assertEqual(socket.sent.count("JOIN #late\r\n"), 2)
                self.assertEqual(socket.sent.count("JOIN #lost\r\n"), 3)
                self.assertFalse(await client.send("lost", ["ignored"]))
                self.assertFalse(await client.send("denied", ["ignored"]))
                self.assertTrue(await client.send("late", ["sent"]))
                self.assertEqual(len(fake.upgrades), 1)
            finally:
                await client.close()

    async def test_close_during_join_failure_cannot_redial(self):
        first, second = FakeSocket(), FakeSocket()
        fake = FakeSession([first, second], [token_payload(), token_payload()])
        client = TwitchIRC("fixture", ["stream"], AsyncMock())
        closing = None

        async def fail_join(line):
            nonlocal closing
            if line.startswith("JOIN "):
                closing = asyncio.create_task(client.close())
                raise ConnectionResetError

        first.on_send = fail_join
        with (
            patch.object(twitch_irc.aiohttp, "ClientSession", side_effect=fake.factory),
            patch.object(twitch_irc, "_MIN_RETRY", 0.001),
        ):
            client.start()
            try:
                first.feed(_LOGIN)
                await until(lambda: closing is not None)
                await asyncio.wait_for(closing, 1)
                self.assertEqual(len(fake.requests), 1)
                self.assertEqual(len(fake.upgrades), 1)
                self.assertEqual(second.sent, [])
                self.assertEqual(fake.active, 0)
                self.assertTrue(fake.closed)
            finally:
                await client.close()

    async def test_slow_partial_send_does_not_replay_a_queued_duplicate(self):
        socket = FakeSocket()
        fake = FakeSession([socket], [token_payload()])
        clock = Mock()
        clock.monotonic.return_value = 100.0
        attempts = []

        async def slow_send(text, **kwargs):
            attempts.append(text)
            if len(attempts) == 2:
                clock.monotonic.return_value += 9
                raise TimeoutError
            if text.endswith(": middle"):
                clock.monotonic.return_value += 9

        destination = SimpleNamespace(send=slow_send)
        with (
            patch.object(twitch_relay, "RELAY_CONFIG", _CONFIG),
            patch.object(twitch_relay, "BOT_OAUTH", "fixture"),
            patch.object(twitch_relay, "time", clock),
            patch.object(twitch_irc, "time", clock),
            patch.object(twitch_relay, "_safe_get_messageable_channel", AsyncMock(return_value=destination)),
            patch.object(twitch_irc.aiohttp, "ClientSession", side_effect=fake.factory),
            patch.dict(twitch_relay._recent_td, {}, clear=True),
            patch.dict(twitch_relay._recent_tw_ids, {}, clear=True),
            self.assertLogs("twitch-relay", level="ERROR"),
        ):
            relay = twitch_relay.TwitchRelay(object())
            await relay.cog_load()
            try:
                line = "@id=one :viewer!viewer@host PRIVMSG #stream :" + "🎮" * 480
                socket.feed(_LOGIN, _ROOM, line, ":viewer!viewer@host PRIVMSG #stream :middle", line, "@id=two :viewer!viewer@host PRIVMSG #stream :next")
                await until(lambda: attempts and attempts[-1].endswith(": next"))
                self.assertEqual(len(attempts), 4)
                self.assertEqual("".join(attempts[:2]), "[Twitch] viewer: " + "🎮" * 480)
            finally:
                await relay.cog_unload()

    async def test_discord_unicode_chunking_keeps_prefix_and_full_text(self):
        with patch.object(twitch_relay, "RELAY_CONFIG", _CONFIG):
            relay = twitch_relay.TwitchRelay(object())
        send = AsyncMock()
        relay.twitch.send = send
        text = "廣東話🎮" * 100
        message = SimpleNamespace(
            author=SimpleNamespace(bot=False, name="player"), guild=object(),
            channel=SimpleNamespace(id=30), content=text,
        )
        await relay._discord_to_twitch(message)
        send.assert_awaited_once()
        channel, chunks = send.await_args.args
        self.assertEqual(channel, "stream")
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(chunk.startswith("[Discord] player: ") for chunk in chunks))
        self.assertTrue(all(len(chunk.encode("utf-8")) <= 400 for chunk in chunks))
        self.assertEqual("".join(chunk.removeprefix("[Discord] player: ") for chunk in chunks), text)
