"""Exercise installed Discord dispatch and TwitchIO against two synthetic routes."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import discord
from discord.ext import commands

from cogs import twitch_relay
from core import twitch_irc
from test_twitch_irc import FakeSocket, token_payload, until


class RelayCompatibilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_live_routes_stay_separate_through_cog_dispatch(self):
        # Use the real session and token parser, replacing only external I/O.
        response = MagicMock()
        response.__aenter__.return_value = SimpleNamespace(
            status=200,
            headers={"Content-Type": "application/json"},
            text=AsyncMock(return_value=json.dumps(token_payload())),
        )
        socket = FakeSocket()
        connection = MagicMock()
        connection.__aenter__.return_value = socket
        routes = [
            {"twitch_channel": "Room", "discord_channel_id": "30"},
            {"twitch_channel": "Stage", "discord_channel_id": 31},
        ]
        destinations = {}
        for channel_id in (30, 31):
            channel = MagicMock(spec=discord.TextChannel)
            channel.id = channel_id
            channel.send = AsyncMock()
            destinations[channel_id] = channel

        async with commands.Bot(command_prefix="!", intents=discord.Intents.none()) as bot:
            with (
                patch.object(twitch_relay, "BOT_OAUTH", "oauth:fixture"),
                patch.object(twitch_relay, "RELAY_CONFIG", routes),
                patch.dict(twitch_relay._recent_td, clear=True),
                patch.dict(twitch_relay._recent_tw_ids, clear=True),
                patch.object(twitch_irc, "_JOIN_INTERVAL", 0),
                patch.object(twitch_irc, "_SEND_INTERVAL", 0),
                patch.object(aiohttp.ClientSession, "request", return_value=response),
                patch.object(aiohttp.ClientSession, "ws_connect", return_value=connection),
                patch.object(bot._connection, "user", SimpleNamespace(id=42)),
                patch.object(bot, "on_error", new_callable=AsyncMock) as dispatch_error,
                patch.object(bot, "get_channel", side_effect=destinations.get),
            ):
                await twitch_relay.setup(bot)
                try:
                    socket.feed(":tmi.twitch.tv 001 bartender :Welcome")
                    await until(lambda: "JOIN #stage\r\n" in socket.sent and "JOIN #room\r\n" in socket.sent)
                    for room in ("stage", "room"):
                        socket.feed(
                            f":bartender!bartender@host JOIN #{room}",
                            f"@id={room} :viewer!viewer@host PRIVMSG #{room} :你好 {room}",
                        )
                    await until(lambda: all(c.send.await_count for c in destinations.values()))
                    for channel_id, room in ((30, "room"), (31, "stage")):
                        channel = destinations[channel_id]
                        channel.send.assert_awaited_once()
                        self.assertEqual(channel.send.await_args.args, (f"[Twitch] viewer: 你好 {room}",))
                        self.assertEqual(channel.send.await_args.kwargs["allowed_mentions"].to_dict(), {"parse": []})
                        bot.dispatch("message", SimpleNamespace(
                            author=SimpleNamespace(id=71, name="Player", bot=False),
                            guild=object(), _state=bot._connection,
                            channel=channel, content=f"收到 {channel_id}", id=channel_id + 10,
                        ))
                    await until(lambda: sum(line.startswith("PRIVMSG ") for line in socket.sent) >= 2)
                    self.assertCountEqual([line for line in socket.sent if line.startswith("PRIVMSG ")], [
                        "PRIVMSG #room :[Discord] Player: 收到 30\r\n",
                        "PRIVMSG #stage :[Discord] Player: 收到 31\r\n",
                    ])
                finally:
                    await bot.remove_cog("TwitchRelay")
                dispatch_error.assert_not_awaited()
                connection.__aexit__.assert_awaited_once()
