from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import discord
from discord.ext import commands

from cogs import twitch_relay


class TwitchLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_extension_load_remove_and_reload_await_transport_cleanup(self) -> None:
        started = asyncio.Event()
        cleaned = asyncio.Event()

        async def run_transport():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                cleaned.set()

        async with commands.Bot(command_prefix="!", intents=discord.Intents.none()) as bot:
            with patch.object(twitch_relay.TwitchIRC, "_run", side_effect=run_transport):
                await twitch_relay.setup(bot)
                await asyncio.wait_for(started.wait(), 1)
                relay = bot.get_cog("TwitchRelay")
                connect_task = relay.twitch._task
                await relay.cog_load()
                self.assertIs(relay.twitch._task, connect_task)

                await bot.remove_cog("TwitchRelay")
                self.assertTrue(cleaned.is_set())
                self.assertTrue(connect_task.cancelled())
                self.assertIsNone(relay.twitch._socket)

                started.clear()
                await twitch_relay.setup(bot)
                await asyncio.wait_for(started.wait(), 1)
                self.assertIsNot(bot.get_cog("TwitchRelay").twitch._task, connect_task)

    async def test_idle_unload_does_not_start_transport(self) -> None:
        relay = twitch_relay.TwitchRelay(object())
        with patch.object(relay.twitch, "_run", new_callable=AsyncMock) as run:
            await relay.cog_unload()
        run.assert_not_awaited()
