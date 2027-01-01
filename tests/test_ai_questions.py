"""Exercise the extension with a temporary grant, synthetic members and mocked HTTP."""
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import config
from cogs import ai_questions as runtime
from features.ai_pilot import Budget, Grant, MODEL
from quick_bar_fakes import interaction, member


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(runtime, "DATA_DIR", self.root))
        self.enterContext(patch.object(config, "GUILD_ID", 1))
        self.enterContext(patch.dict(os.environ, {
            "AI_PILOT_ENABLED": "1", "AI_PILOT_MEMBERS": "10",
            "AI_PILOT_CHANNELS": "100", "OPENAI_API_KEY": "fixture-only"}, clear=True))
        self.make = self.enterContext(patch.object(runtime.aiohttp, "ClientSession"))
        self.session = self.make.return_value
        self.session.close = AsyncMock()
        self.bot = MagicMock()
        self.bot.add_cog = AsyncMock()
        self.bot.user = NS(id=22)
        self.bot.get_command.return_value = None
        self.me = member(22, bot=True)
        self.guild = NS(id=1, unavailable=False, fetch_member=AsyncMock(return_value=self.me))
        self.bot.get_guild.return_value = self.guild
        self.actor = member(10, guild=self.guild)
        self.actor.pending = False
        self.actor.roles = [NS(id=config.VERIFIED_ROLE_ID)]
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.guild, self.channel.id = self.guild, 100
        self.channel.type = discord.ChannelType.text
        self.channel.is_nsfw.return_value = False
        self.channel.permissions_for.return_value = discord.Permissions.all()
        self.access = self.enterContext(patch.object(runtime, "fresh_access", AsyncMock(
            return_value=(self.actor, self.channel))))
        self.now = datetime.now(timezone.utc)
        self.budget = Budget(self.root/"ai_pilot.sqlite3",
                             Grant(100000, 80000, self.now-timedelta(hours=1), self.now+timedelta(hours=1)))

    async def start(self):
        self.budget.initialize()
        await runtime.setup(self.bot)
        self.bot.add_cog.assert_awaited_once()
        return self.bot.add_cog.await_args.args[0]

    async def test_missing_ledger_and_grant_disabled(self):
        await runtime.setup(self.bot)
        self.assertFalse(self.budget.path.exists())
        self.budget.initialize()
        for setting in ("AI_PILOT_ENABLED", "AI_PILOT_MEMBERS", "AI_PILOT_CHANNELS", "OPENAI_API_KEY"):
            with patch.dict(os.environ, {setting: ""}):
                await runtime.setup(self.bot)
        self.assertTrue(self.budget.reserve(99, self.now))
        await runtime.setup(self.bot)
        self.make.assert_not_called()
        self.bot.add_cog.assert_not_awaited()

    async def test_private_owner_and_shutdown(self):
        cog = await self.start()
        i = interaction(self.actor, guild=self.guild)
        i.client = self.bot
        form = cog.service.private_form(i)
        self.assertTrue(await form.valid(i))
        i.user = member(11)
        self.assertIsNone(cog.service.private_form(i))
        self.assertFalse(await form.valid(i))
        i.user = self.actor
        await cog.cog_unload()
        self.assertFalse(await form.valid(i))
        self.session.close.assert_awaited_once()
        self.session.post.assert_not_called()

    async def test_actual_listener_and_recheck(self):
        cog = await self.start()
        m = NS(id=75, guild=self.guild, channel=self.channel, author=self.actor,
               content="<@22> 點防反擊？", mentions=[self.bot.user], role_mentions=[], webhook_id=None,
               stickers=[], attachments=[], reference=None, edited_at=None,
               type=discord.MessageType.default, mention_everyone=False, created_at=self.now,
               reply=AsyncMock(), to_reference=MagicMock())
        self.channel.fetch_message.return_value = m
        await cog.on_message(m)
        view = m.reply.await_args.kwargs["view"]
        i = interaction(self.actor, guild=self.guild)
        i.client = self.bot
        i.message.flags = discord.MessageFlags(ephemeral=True)
        await view.children[0].callback(i)
        preview = i.edit_original_response.await_args.kwargs["view"]
        self.session.post.assert_not_called()
        response = self.session.post.return_value.__aenter__.return_value
        response.status = 200
        response.json.return_value = dict(status="completed", model=MODEL,
            usage=dict(input_tokens=100, output_tokens=50),
            output=[dict(type="message", role="assistant", content=[dict(type="output_text", text="留防中。")])])
        await preview.children[0].callback(i)
        self.session.post.assert_called_once()
        self.assertEqual(self.session.post.call_args.kwargs["json"]["input"], "點防反擊？")
        self.channel.send.assert_awaited_once()
        m.id += 1
        self.actor.roles.clear()
        await cog.on_message(m)
        m.reply.assert_awaited_once()
        self.session.post.assert_called_once()
        await cog.cog_unload()

    async def test_pending_member_rejected_on_refresh(self):
        cog = await self.start()
        i = interaction(self.actor, guild=self.guild)
        i.client = self.bot
        form = cog.service.private_form(i)
        self.actor.pending = True
        self.assertIsNone(cog.service.private_form(i))
        self.assertFalse(await form.valid(i))
        self.assertIsNone(await cog.service.channel(1, 10, 100))
        self.session.post.assert_not_called()
        await cog.cog_unload()

    async def test_exhaustion_blocks_both_entries_and_outstanding_form(self):
        cog = await self.start()
        i = interaction(self.actor, guild=self.guild)
        i.client = self.bot
        form = cog.service.private_form(i)
        for request in range(1, 9):
            self.assertTrue(self.budget.reserve(request, self.now))
            self.assertFalse(cog.service.pilot.accepting())
            self.budget.complete(request)
        self.assertIsNone(cog.service.private_form(i))
        self.assertFalse(await cog.service.pilot.offer(90))
        with patch.object(cog.service, "current", AsyncMock(return_value=True)):
            self.assertIsNone(await cog.service.quote(NS(message=90)))
        await form.on_submit(i)
        self.assertNotIn("view", i.response.send_message.await_args.kwargs)
        self.session.post.assert_not_called()
        await cog.cog_unload()
