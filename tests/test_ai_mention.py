"""Synthetic mentions through the SDK listener, quote and owner-only buttons."""
import asyncio
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

import config
from bot import Bot
from features.ai_mention import PublicQuestions, Quote, Source, question, setup
from ai_trial import Funding, HK, Refused, Trial, _balance, held_savings
from ai_private_trial import FixtureClock, PrivateTrial
from quick_bar_fakes import interaction, member


class SyntheticQuestions:
    """Allow-listed fixture only. Never call a provider or consult a private transcript."""
    routes = {201: "FC", 202: "TFT"}
    examples = {
        ("FC", "4231 點防反擊？"): "FC · 可以試下留一名防中留守。",
        ("TFT", "點樣站位？"): "TFT · 試下將主力放後排，按對手位置調整。",
    }

    def __init__(self, ledger, clock, bot_user):
        self.ledger, self.now, self.bot_user = ledger, clock, bot_user
        self.messages = {}
        self.verified = self.region = self.readable = self.writable = self.bot_writable = True
        self.unknown = False
        self.outbox = []

    def lookup(self, source):
        m = self.messages.get(source.message)
        if (not m or source.author != 10 or source.guild != 1
                or source != Source(m.guild.id, m.channel.id, m.author.id, m.id)
                or not all(flag is True for flag in
                           (self.verified, self.region, self.readable, self.writable, self.bot_writable))
                or not timedelta() <= self.now() - m.created_at < timedelta(seconds=90)):
            return None
        key = self.routes.get(m.channel.id), question(m, self.bot_user)
        return key if key in self.examples else None

    async def offer(self, source):
        if (not self.lookup(source) or str(source.message) in self.ledger.snapshot()["requests"]):
            return False
        # Persist only the synthetic source key before attempting even a silent reply.
        with closing(sqlite3.connect(self.ledger.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS offered (
                guild INTEGER, channel INTEGER, message INTEGER, PRIMARY KEY(guild, channel, message))""")
            added = db.execute("INSERT OR IGNORE INTO offered VALUES(?, ?, ?)",
                               (source.guild, source.channel, source.message))
            return added.rowcount == 1

    async def quote(self, source):
        pair = self.lookup(source)
        if not pair:
            return None
        state = self.ledger.snapshot()
        return Quote(pair[0], _balance(state, "sim-A", "daily"), state["start"])

    async def confirm(self, source, quote):
        pair = self.lookup(source)
        if not pair or quote != await self.quote(source):
            return False
        try:
            t = self.ledger.reserve("sim-A", source.message, self.now(), choice="terra",
                                    region_confirmed=True, expected_source="saved",
                                    expected_remaining=quote.available)
        except Refused:
            return False
        if self.unknown:
            raise TimeoutError
        self.ledger.settle(t.cycle, source.message, "terra", 1000, 200)
        self.outbox.append((source.channel, self.examples[pair], discord.AllowedMentions.none()))
        return True


class TagEntry(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(config, "GUILD_ID", 1))
        self.clock = FixtureClock(datetime(2027, 1, 12, 8, tzinfo=HK))
        self.ledger = Trial(Path(root)/"tag.db", enabled=True)
        self.ledger.open(self.clock().date(), 30, Funding(10_000_000, 8_000_000, True, True, True, True),
                         {"sim-A": (10, 0)})
        self.ledger.checkin("sim-A", self.clock(), region_confirmed=True)
        self.bot = commands.Bot(command_prefix=commands.when_mentioned, intents=discord.Intents.none())
        self.bot._connection.user = NS(id=99, name="Con9sole-Bartender", display_name="Con9sole")
        self.svc = SyntheticQuestions(self.ledger, self.clock, self.bot.user)
        self.guild = NS(id=1)
        self.menu = NS(send_mention_menu=AsyncMock())
        self.bot.process_commands = AsyncMock()
        self.m = self.message()
        await setup(self.bot)
        self.cog = self.bot.get_cog("PublicQuestions")
        self.listener, = self.bot.extra_events["on_message"]

    def message(self, content="<@99> 4231 點防反擊？", channel=201, mid=72):
        ch = MagicMock(spec=discord.TextChannel)
        ch.id, ch.guild, ch.name = channel, self.guild, "改咗名都一樣"
        m = NS(id=mid, guild=self.guild, channel=ch, author=member(10, guild=self.guild),
               content=content, mentions=[self.bot.user], role_mentions=[], webhook_id=None,
               stickers=[], attachments=[], reference=None, edited_at=None,
               type=discord.MessageType.default, mention_everyone=False, created_at=self.clock(),
               reply=AsyncMock())
        self.svc.messages[mid] = m
        return m

    async def open(self, msg=None):
        self.cog.service = self.svc
        msg = msg or self.m
        await self.listener(msg)
        reply = msg.reply.await_args
        self.assertTrue(reply.kwargs["silent"])
        self.assertFalse(reply.kwargs["mention_author"])
        self.assertEqual(reply.kwargs["allowed_mentions"].to_dict()["parse"], [])
        self.assertNotIn("現有", reply.args[0])
        return reply.kwargs["view"]

    async def click(self, view, button=0, *, user=10, channel=201, private=True):
        i = interaction(member(user), guild=self.guild)
        i.client, i.channel_id = self.bot, channel
        i.message.flags = discord.MessageFlags(ephemeral=private)
        await view.children[button].callback(i)
        if i.response.defer.await_count:
            self.assertTrue(i.response.defer.await_args.kwargs["ephemeral"])
            return i.edit_original_response.await_args.kwargs
        if i.response.send_message.await_count:
            self.assertTrue(i.response.send_message.await_args.kwargs["ephemeral"])
        return {}

    def balance(self):
        return _balance(self.ledger.snapshot(), "sim-A", "daily")

    async def test_ordinary_mention_preserves_menu_and_disabled_question_is_inert(self):
        await self.listener(self.m)
        self.m.reply.assert_not_awaited()
        self.assertFalse(self.ledger.snapshot()["requests"])
        self.cog.service = self.svc
        bare = self.message("<@99>")
        with patch.object(self.bot, "get_cog", return_value=self.menu):
            await Bot.on_message(self.bot, bare)
            await self.listener(bare)
        self.menu.send_mention_menu.assert_awaited_once_with(bare)
        bare.reply.assert_not_awaited()
        self.assertEqual(self.balance(), 1)

    async def test_author_confirm_once_no_private_history(self):
        with patch.object(PrivateTrial, "read", side_effect=AssertionError("private access")):
            await Bot.on_message(self.bot, self.m)
            opening = await self.open()
            await self.listener(self.m)
            self.m.reply.assert_awaited_once()
            await self.click(opening, user=11)
            quote = await self.click(opening)
            self.assertIn("確認後餘 0", quote["content"])
            a, b = quote["view"], (await self.click(opening))["view"]
            await self.click(a, user=11)
            await self.click(a, channel=202)
            await self.click(a, private=False)
            self.assertEqual(self.balance(), 1)
            self.assertFalse(self.svc.outbox)
            await asyncio.gather(self.click(a), self.click(b))
        self.assertEqual(self.balance(), 0)
        [(cid, text, mentions)] = self.svc.outbox
        self.assertEqual(cid, 201)
        self.assertTrue(text.startswith("FC"))
        self.assertNotIn("點防反擊", text)
        self.assertEqual(mentions.to_dict()["parse"], [])
        self.restart()
        await self.listener(self.m)
        self.m.reply.assert_awaited_once()
        new = await self.open(self.message(mid=73))
        result = await self.click(new)
        self.assertIn("不足", result["content"])
        self.assertNotIn("view", result)

    async def test_legacy_syntax_no_space_and_channel_id(self):
        self.bot.user.display_name = "Con9sole"
        view = await self.open(self.message("<@!99>點樣站位？", 202))
        quote = await self.click(view, channel=202)
        await self.click(quote["view"], channel=202)
        self.assertEqual(self.svc.outbox[0][:2], (202, self.svc.examples["TFT", "點樣站位？"]))

    async def test_no_accidental_trigger(self):
        self.cog.service = self.svc
        for raw in ("@Con9sole 點樣站位？", "<@88> test", "講起 <@99> test", "<@99> <@99>",
                    "<@99> /menu", "<@99> @everyone", "<@99> help", "<@99>"+"字"*200):
            m = self.message(raw)
            if " help" not in raw:
                self.assertIsNone(question(m, self.bot.user))
            await self.listener(m)
            m.reply.assert_not_awaited()
        for change in (dict(guild=None), dict(author=member(10, bot=True)), dict(webhook_id=9),
                       dict(mentions=[]), dict(attachments=[1]), dict(reference=object()),
                       dict(edited_at=self.clock()), dict(mention_everyone=True), dict(role_mentions=[2])):
            m = self.message()
            vars(m).update(change)
            self.assertIsNone(question(m, self.bot.user))
            await self.listener(m)
            m.reply.assert_not_awaited()
        m = self.message(channel=909)
        await self.listener(m)
        m.reply.assert_not_awaited()
        self.assertEqual(self.balance(), 1)

    async def test_cancel_expiry_disable_edit_delete_and_role_changes(self):
        for index, change in enumerate(("cancel", "expired", "off", "edit", "delete", "verified",
                                        "readable", "region", "writable", "bot_writable"), start=101):
            self.svc = SyntheticQuestions(self.ledger, self.clock, self.bot.user)
            msg = self.message(mid=index)
            entry = await self.open(msg)
            form = (await self.click(entry))["view"]
            if change == "expired":
                self.clock.advance(timedelta(seconds=90))
            elif change == "off":
                self.cog.cog_unload()
            elif change == "edit":
                msg.edited_at = self.clock()
            elif change == "delete":
                del self.svc.messages[index]
            elif change != "cancel":
                setattr(self.svc, change, False)
            await self.click(form, int(change == "cancel"))
            await self.click(form)
            self.assertFalse(self.svc.outbox)
            self.assertEqual(self.balance(), 1)

    async def test_uncertain_usage_held_without_retry(self):
        entry = await self.open()
        form = (await self.click(entry))["view"]
        self.svc.unknown = True
        result = await self.click(form)
        self.assertIn("待確認", result["content"])
        await self.click(form)
        self.assertEqual(held_savings(self.ledger.snapshot(), "sim-A"), 1)
        self.assertFalse(self.svc.outbox)

    async def test_command_passthrough_failure_and_stale_balance(self):
        self.cog.service = self.svc
        other = self.message("<@99> help")
        with patch.object(self.svc, "offer", new=AsyncMock()) as check:
            await self.listener(other)
            check.assert_not_awaited()
        self.m = self.message()
        entry = await self.open()
        with patch.object(self.svc, "quote", side_effect=TimeoutError):
            self.assertNotIn("view", await self.click(entry))
        preview = (await self.click(entry))["view"]
        self.ledger.reserve("sim-A", 41, self.clock(), choice="terra", region_confirmed=True)
        result = await self.click(preview)
        self.assertIn("未新增扣點", result["content"])
        self.assertFalse(self.svc.outbox)
        self.assertEqual(set(self.ledger.snapshot()["requests"]), {"41"})

    async def test_unknown_game_and_duplicate_mention_are_inert(self):
        self.cog.service = self.svc
        for msg in (self.message(channel=801), self.message("<@99> <@!99> 4231 點防反擊？"),
                    self.message("<@99> 4231 點防反擊？", channel=202)):
            await self.listener(msg)
            msg.reply.assert_not_awaited()
        self.assertFalse(self.ledger.snapshot()["requests"])

    def restart(self):
        self.ledger = Trial(self.ledger.path, enabled=True)
        self.svc = SyntheticQuestions(self.ledger, self.clock, self.bot.user)
        self.svc.messages[self.m.id] = self.m
        self.cog.service = self.svc

    async def test_cancel_and_uncertain_offer_cannot_be_reissued_after_restart(self):
        entry = await self.open()
        await self.click((await self.click(entry))["view"], 1)
        self.restart()
        await self.listener(self.m)
        self.m.reply.assert_awaited_once()
        self.m = self.message(mid=73)
        self.m.reply.side_effect = TimeoutError
        await self.listener(self.m)
        self.restart()
        await self.listener(self.m)
        self.m.reply.assert_awaited_once()
        self.assertEqual(self.balance(), 1)
        self.assertFalse(self.svc.outbox)


class PilotEntry(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = TagEntry.asyncSetUp
    message = TagEntry.message
    click = TagEntry.click
    open = TagEntry.open

    async def test_confirm_only_pilot(self):
        from features.ai_mention import TrialQuestions
        from features.ai_pilot import Pilot, Budget, Grant, MODEL
        self.m.to_reference = MagicMock()
        self.m.channel.send = AsyncMock()
        clock = self.clock
        budget = Budget(Path(self.enterContext(TemporaryDirectory()))/"pilot.db",
                        Grant(100000, 80000, clock(), clock() + timedelta(days=1)))
        budget.initialize()
        post = MagicMock()
        reply = post.return_value.__aenter__.return_value
        reply.status = 200
        reply.json.return_value = dict(status="completed", model=MODEL,
            usage=dict(input_tokens=100, output_tokens=50),
            output=[dict(type="message", role="assistant",
                         content=[dict(type="output_text", text="留一個防中。")])])
        pilot = Pilot(budget, enabled=True, post=post, clock=clock)
        self.svc = TrialQuestions(self.bot, pilot, AsyncMock(return_value=self.m))
        preview = await self.click(await self.open())
        self.assertIn("OpenAI", preview["content"])
        self.assertIn("免費試用", preview["content"])
        await self.click(preview["view"], user=11)
        post.assert_not_called()
        await self.click(preview["view"])
        self.assertEqual(post.call_args.kwargs["json"]["input"], "4231 點防反擊？")
        await self.listener(self.m)
        self.m.reply.assert_awaited_once()
        self.m.channel.send.assert_awaited_once()
        self.assertTrue(self.m.channel.send.await_args.kwargs["silent"])
        self.assertEqual(self.m.channel.send.await_args.kwargs["allowed_mentions"].to_dict()["parse"], [])
        post.assert_called_once()
