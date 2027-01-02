import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, MagicMock

from features.ai_pilot import Budget, Grant, HOLD, MODEL, Pilot, ENDPOINT


class PilotChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        self.end = self.now + timedelta(days=8)
        self.path = Path(self.enterContext(TemporaryDirectory())) / "grant.db"
        self.budget = Budget(self.path, Grant(2_500_000, 2_000_000, self.now, self.end))
        self.budget.initialize()
        self.post = MagicMock()
        self.response = self.post.return_value.__aenter__.return_value
        self.response.status = 200
        self.data = dict(model=MODEL, status="completed", usage=dict(input_tokens=512, output_tokens=350),
                         output=[dict(type="message", role="assistant",
                                      content=[dict(type="output_text", text="留一個防中。")])])
        self.response.json.return_value = self.data
        self.ok = AsyncMock(return_value=True)
        self.svc = Pilot(self.budget, post=self.post, enabled=True, clock=lambda: self.now)

    async def ask(self, key=1, consent=True):
        return await self.svc.ask(key, "點防反擊？", consent=consent, permitted=self.ok)

    async def test_gates_and_expiry(self):
        self.svc.enabled = False
        self.assertIsNone(await self.ask())
        self.svc.enabled = True
        self.assertIsNone(await self.ask(consent=False))
        self.ok.return_value = False
        self.assertIsNone(await self.ask())
        self.ok.return_value = True
        self.now = self.end
        self.assertIsNone(await self.ask())
        self.post.assert_not_called()

    async def test_no_replay_or_personal_metadata(self):
        self.assertEqual(await self.ask(), "留一個防中。")
        self.svc.budget = Budget(self.path, self.budget.grant)
        self.assertIsNone(await self.ask())
        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.args, (ENDPOINT,))
        body = self.post.call_args.kwargs["json"]
        self.assertEqual(body["input"], "點防反擊？")
        self.assertFalse(body["store"])
        self.assertEqual(set(body), {"model", "input", "instructions", "max_output_tokens",
                                     "store", "truncation", "service_tier", "tools"})
        self.assertNotIn(body["input"].encode(), self.path.read_bytes())

    async def test_hold_unknown_and_restart(self):
        self.response.status = 429
        self.assertIsNone(await self.ask())
        self.svc.budget = Budget(self.path, self.budget.grant)
        self.assertIsNone(await self.ask(2))
        self.post.assert_called_once()

    async def test_bad_usage_discards(self):
        self.data["usage"]["input_tokens"] = 2001
        self.assertIsNone(await self.ask())
        self.assertIsNone(await self.ask(2))
        self.post.assert_called_once()

    async def test_revocation(self):
        self.ok.side_effect = [True, True, False]
        self.assertIsNone(await self.ask())
        self.post.assert_called_once()

    async def test_cap_and_race(self):
        self.assertEqual(self.budget.grant.limit(self.now), 2_000_000)
        self.assertEqual(self.budget.grant.limit(self.end), 0)
        self.svc.budget = Budget(self.path, Grant(HOLD * 2, HOLD * 2, self.now, self.end))
        self.assertIsNone(await self.ask(4))
        self.svc.budget = Budget(self.path.with_name("smaller.db"),
                                 Grant(HOLD * 2, HOLD * 2, self.now, self.end))
        self.svc.budget.initialize()
        replies = await asyncio.gather(self.ask(5), self.ask(6))
        self.assertEqual(replies.count("留一個防中。"), 1)
        self.assertIsNone(await self.ask(7))
        self.post.assert_called_once()

    async def test_private_consent(self):
        import discord
        import config
        from unittest.mock import patch
        from features.ai_mention import PrivateQuestion
        from quick_bar_fakes import interaction, member
        self.enterContext(patch.object(config, "GUILD_ID", 1))
        i = interaction()
        i.message.flags = discord.MessageFlags(ephemeral=True)
        form = PrivateQuestion(self.svc, i.user.id, i.channel_id, self.ok)
        form.prompt._value = "私人提問"
        started, resume = asyncio.Event(), asyncio.Event()

        async def delayed(_):
            started.set()
            await resume.wait()
            return True

        form.access = delayed
        first = asyncio.create_task(form.on_submit(i))
        await started.wait()
        form.prompt._value = "另一題"
        second = interaction()
        second.id += 1
        concurrent = asyncio.create_task(form.on_submit(second))
        await asyncio.sleep(0)
        resume.set()
        await asyncio.gather(first, concurrent)
        self.assertNotIn("view", second.response.send_message.await_args.kwargs)
        kwargs = i.response.send_message.await_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        self.assertIn("OpenAI", i.response.send_message.await_args.args[0])
        wrong = interaction(member(12))
        wrong.message.flags = discord.MessageFlags(ephemeral=True)
        await kwargs["view"].children[0].callback(wrong)
        self.post.assert_not_called()
        await kwargs["view"].children[0].callback(i)
        self.assertEqual(self.post.call_args.kwargs["json"]["input"], "私人提問")
        self.assertTrue(i.response.defer.await_args.kwargs["ephemeral"])
        self.assertIn("留一個防中", i.edit_original_response.await_args.kwargs["content"])
        i.channel.send.assert_not_called()

    async def test_private_cancel_wins_before_access_returns(self):
        import config
        import discord
        from unittest.mock import patch
        from features.ai_mention import PrivateQuestion
        from quick_bar_fakes import interaction, member

        self.enterContext(patch.object(config, "GUILD_ID", 1))

        def click(owner=10, private=True):
            i = interaction(member(owner))
            i.message.flags = discord.MessageFlags(ephemeral=private)
            return i

        i = click()
        form = PrivateQuestion(self.svc, i.user.id, i.channel_id, self.ok)
        form.prompt._value = "合成私人提問"
        await form.on_submit(i)
        view = i.response.send_message.await_args.kwargs["view"]
        accept, cancel = view.children
        wrong_server, wrong_channel = click(), click()
        wrong_server.guild_id = 2
        wrong_channel.channel_id = 101
        for invalid in (click(11), click(private=False), wrong_server, wrong_channel):
            await cancel.callback(invalid)
            self.assertFalse(view.is_finished())

        revoked = click()
        resume = asyncio.Event()

        async def access(event):
            if event is revoked:
                await resume.wait()
                return False
            return True

        form.access = access
        cancelling = asyncio.create_task(cancel.callback(revoked))
        await asyncio.sleep(0)
        try:
            await accept.callback(click())
        finally:
            resume.set()
            await cancelling
        self.post.assert_not_called()
        revoked.response.edit_message.assert_awaited_once()
        self.assertIsNone(revoked.response.edit_message.await_args.kwargs["view"])
        self.assertTrue(view.is_finished())

    async def test_private_cancel_while_confirmation_is_checking(self):
        import config
        import discord
        from unittest.mock import patch
        from features.ai_mention import PrivateQuestion
        from quick_bar_fakes import interaction

        self.enterContext(patch.object(config, "GUILD_ID", 1))
        i, withdraw = interaction(), interaction()
        i.message.flags = withdraw.message.flags = discord.MessageFlags(ephemeral=True)
        form = PrivateQuestion(self.svc, i.user.id, i.channel_id, self.ok)
        form.prompt._value = "合成私人提問"
        await form.on_submit(i)
        accept, cancel = i.response.send_message.await_args.kwargs["view"].children
        waiting, resume = asyncio.Event(), asyncio.Event()

        async def slow(event):
            if event is i:
                waiting.set()
                await resume.wait()
            return True

        form.access = slow
        pending = asyncio.create_task(accept.callback(i))
        try:
            await asyncio.wait_for(waiting.wait(), timeout=2)
            await cancel.callback(withdraw)
        finally:
            resume.set()
            await pending
        withdraw.response.edit_message.assert_awaited_once()
        self.post.assert_not_called()
        i.response.defer.assert_not_awaited()

    async def test_unsent_access_error_has_no_hold(self):
        self.ok.side_effect = [True, OSError()]
        self.assertIsNone(await self.ask())
        self.post.assert_not_called()
        self.ok.side_effect = None
        self.assertIsNotNone(await self.ask(11))

    async def test_disabled_during_final_check(self):
        seen = 0

        async def access():
            nonlocal seen
            seen += 1
            if seen == 3:
                self.svc.enabled = False
            return True
        self.ok.side_effect = access
        self.assertIsNone(await self.ask())
        self.post.assert_called_once()

    async def test_discord_limit_after_escaping(self):
        from features.ai_mention import render_answer
        self.assertIsNone(render_answer("*" * 1500))
        self.assertIsNone(render_answer("🎮" * 1500))
        self.assertIn("正常", render_answer("正常"))
