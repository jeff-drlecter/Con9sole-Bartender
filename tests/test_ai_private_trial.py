"""Offline isolation, reauthorization and explicit consent, using two synthetic accounts."""
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import discord

from ai_trial import Funding, HK, Refused, Trial, _balance
from ai_private_trial import Access, Consent, FixtureClock, PrivateTrial
from quick_bar_fakes import interaction, member


class Conversations(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.clock = FixtureClock(datetime(2027, 1, 11, 8, tzinfo=HK))
        self.n = 50
        self.ledger = Trial(Path(root.name) / "synthetic.db", enabled=True)
        funds = Funding(10_000_000, 8_000_000, True, True, True, True)
        self.ledger.open(self.clock().date()-timedelta(days=7), 30, funds,
                         {"sim-A": (10, 0), "sim-B": (10, 0)})
        for days in reversed(range(8)):
            for key in ("sim-A", "sim-B"):
                self.ledger.checkin(key, self.clock()-timedelta(days=days), region_confirmed=True)
        both = frozenset([201, 202])
        self.people = {k: Access(1, k, True, True, True, both, both, both) for k in [10, 11]}
        self.session = self.service()
        self.fc = self.session.start(10, "FC")
        self.tft = self.session.start(10, "TFT")

    def service(self, enabled=True):
        return PrivateTrial(self.ledger, self.people.get, self.clock, enabled=enabled)

    async def ask(self, key, query="開始", *, form=None, user=10, guild=1):
        form = form or self.session.question(user, key)
        i = interaction(member(user))
        self.n += 1
        i.id, i.guild_id = self.n, guild
        form.question._refresh_state(i, {"value": query})
        await form.on_submit(i)
        result = i.response.send_message.await_args
        self.assertTrue(result.kwargs["ephemeral"])
        self.assertEqual(result.kwargs["allowed_mentions"].to_dict()["parse"], [])
        return result.args[0]

    def balance(self):
        return _balance(self.ledger.snapshot(), "sim-A", "daily")

    async def test_personal_modal_and_switching(self):
        for key, prompt, expected in [(self.fc, "開始", "FC · 第 1"), (self.tft, "開始", "TFT · 第 1"),
                                      (self.fc, "再講", "FC · 第 2"), (self.tft, "再講", "TFT · 第 2")]:
            self.assertIn(expected, await self.ask(key, prompt))
        self.assertEqual(self.balance(), 4)
        self.assertNotIn("TFT", str(self.session.read(10, self.fc)))
        self.assertNotIn("FC", str(self.session.read(10, self.tft)))
        self.assertEqual(self.session.listing(11), [])
        self.assertEqual(self.session.outbox, [])

    async def test_another_member_cannot_use_controls_or_read(self):
        await self.ask(self.fc)
        token, _, _ = self.session.preview(10, self.fc, 0)
        for action in [lambda: self.session.read(11, self.fc), lambda: self.session.delete(11, self.fc),
                       lambda: self.session.question(11, self.fc), lambda: self.session.preview(11, self.fc, 0),
                       lambda: self.session.decide(11, token, confirm=True)]:
            with self.assertRaises(Refused):
                action()
        form = self.session.question(10, self.fc)
        self.assertIn("無法", await self.ask(self.fc, form=form, user=11))
        self.assertIn("無法", await self.ask(self.fc, form=form, guild=5))
        self.assertEqual(self.balance(), 7)
        self.assertEqual(self.session.outbox, [])

    async def test_one_answer_only_and_one_shot(self):
        await self.ask(self.fc, "私人例子")
        await self.ask(self.fc, "再講")
        with self.assertRaises(Refused):
            self.session.preview(10, self.fc, 0)
        token, target, body = self.session.preview(10, self.fc, 1)
        self.assertEqual(target, 201)
        for private in ("私人例子", "再講", "第 2", "sim-A", "點", "@"):
            self.assertNotIn(private, body)
        self.assertEqual(self.session.outbox, [])
        def submit():
            try:
                return self.session.decide(10, token, confirm=True)
            except Refused:
                return False
        self.assertEqual(sum(await asyncio.gather(*(asyncio.to_thread(submit) for _ in range(4)))), 1)
        [(channel, text, mentions, silent)] = self.session.outbox
        self.assertEqual((channel, text), (target, body))
        self.assertTrue(silent)
        self.assertEqual(mentions.to_dict()["parse"], [])

    async def test_cancel_timeout_tamper_and_delete(self):
        await self.ask(self.tft)
        def preview():
            return self.session.preview(10, self.tft, 0)[0]
        cancelled = preview()
        self.assertFalse(self.session.decide(10, cancelled))
        with self.assertRaises(Refused):
            self.session.decide(10, cancelled, confirm=True)
        expired = preview()
        self.clock.advance(timedelta(seconds=91))
        self.assertNotIn(expired, self.session.offers)
        with self.assertRaises(Refused):
            self.session.decide(10, expired, confirm=True)
        token = preview()
        pending = preview()
        self.session.chats[self.tft].turns[0] = ("開始", "@everyone 合成私人例子")
        with self.assertRaises(Refused):
            self.session.decide(10, token, confirm=True)
        self.session.delete(10, self.tft)
        with self.assertRaises(Refused):
            self.session.decide(10, pending, confirm=True)
        self.assertEqual(self.session.outbox, [])

    async def test_permission_change_before_send_and_submit(self):
        await self.ask(self.fc)
        saved = self.people[10]
        for attr in ("verified", "region", "private", "readable", "writable", "bot_writable"):
            token, _, _ = self.session.preview(10, self.fc, 0)
            form = self.session.question(10, self.fc)
            self.people[10] = replace(saved, **{attr: frozenset() if attr.endswith("able") else False})
            with self.assertRaises(Refused):
                self.session.decide(10, token, confirm=True)
            if attr not in ("writable", "bot_writable"):
                self.assertIn("無法", await self.ask(self.fc, form=form))
            self.people[10] = saved
            with self.assertRaises(Refused):
                self.session.decide(10, token, confirm=True)
        self.assertEqual(self.session.outbox, [])
        self.assertEqual(self.balance(), 7)

    async def test_disabled_restart_delete_and_lifetime(self):
        service = self.service(False)
        with self.assertRaises(Refused):
            service.start(10, "FC")
        await self.ask(self.fc)
        offer, _, _ = self.session.preview(10, self.fc, 0)
        restarted = self.service()
        with self.assertRaises(Refused):
            restarted.decide(10, offer, confirm=True)
        self.assertEqual(restarted.listing(10), [])
        self.assertNotIn("組隊", str(self.ledger.snapshot()))
        form = self.session.question(10, self.fc)
        old = self.session.chats[self.fc]
        self.clock.advance(timedelta(minutes=30))
        self.assertFalse(self.session.chats or old.turns or self.session.offers)
        self.assertEqual(self.session.listing(10), [])
        self.assertIn("無法", await self.ask(self.fc, form=form))
        self.assertEqual(self.session.offers, {})
        other = self.session.start(10, "TFT")
        form = self.session.question(10, other)
        self.session.enabled = False
        self.assertIn("無法", await self.ask(other, form=form))
        self.assertEqual(self.balance(), 7)

    async def test_stale_double_form_and_context_ceiling(self):
        old = self.session.question(10, self.fc)
        await self.ask(self.fc)
        self.assertIn("無法", await self.ask(self.fc, form=old))
        self.session.chats[self.fc].turns.append(("測試", "字"*600))
        self.assertIn("無法", await self.ask(self.fc, "再講"))
        self.assertEqual(self.balance(), 7)

    async def test_exact_private_preview_and_buttons(self):
        await self.ask(self.fc)
        def preview():
            return Consent(self.session, 10, self.fc, 0)

        async def tap(view, action, *, user=10, private=True):
            inter = interaction(member(user))
            inter.message.flags = discord.MessageFlags(ephemeral=private)
            await view.children[action].callback(inter)
            result = inter.response.send_message.await_args
            self.assertTrue(result.kwargs["ephemeral"])
            return result.args[0]

        view = preview()
        self.assertIn("FC 遊戲頻道（201）", view.content)
        self.assertIn("失效", await tap(view, 0, user=11))
        self.assertIn("失效", await tap(view, 0, private=False))
        self.assertIn("取消", await tap(view, 1))
        self.assertIn("失效", await tap(view, 0))
        self.assertEqual(self.session.outbox, [])
        view = preview()
        await asyncio.gather(tap(view, 0), tap(view, 0))
        self.assertEqual(len(self.session.outbox), 1)
        self.assertEqual(view.content.splitlines()[1], self.session.outbox[0][1])

    async def test_form_expires_even_if_sdk_timeout_not_scheduled(self):
        expired = self.session.question(10, self.fc)
        self.clock.advance(timedelta(seconds=90))
        self.assertIn("無法", await self.ask(self.fc, form=expired))
        self.assertEqual(self.balance(), 8)
        self.assertIn("無法", await self.ask(self.fc, "@everyone"))
        self.assertEqual(self.balance(), 8)
        await self.ask(self.fc)
        token, _, _ = self.session.preview(10, self.fc, 0)
        self.session.shutdown()
        self.assertFalse(self.session.chats or self.session.offers)
        with self.assertRaises(Refused):
            self.session.decide(10, token, confirm=True)
        self.assertFalse(self.session.outbox)

    async def test_delete_after_loss_of_channel_does_not_require_read_access(self):
        await self.ask(self.fc)
        token, _, _ = self.session.preview(10, self.fc, 0)
        saved = self.people[10]
        self.people[10] = replace(saved, readable=frozenset())
        with self.assertRaises(Refused):
            self.session.read(10, self.fc)
        with self.assertRaises(Refused):
            self.session.delete(11, self.fc)
        self.session.delete(10, self.fc)
        self.people[10] = saved
        with self.assertRaises(Refused):
            self.session.read(10, self.fc)
        with self.assertRaises(Refused):
            self.session.decide(10, token, confirm=True)
        self.assertFalse(self.session.outbox)

    async def test_parallel_previews_for_same_answer_only_publish_once(self):
        await self.ask(self.fc)
        await self.ask(self.fc, "再講")
        other = self.session.preview(10, self.fc, 1)[0]
        tokens = [self.session.preview(10, self.fc, 0)[0] for _ in range(2)]

        def confirm(token):
            try:
                return self.session.decide(10, token, confirm=True)
            except Refused:
                return False

        results = await asyncio.gather(*(asyncio.to_thread(confirm, t) for t in tokens))
        self.assertEqual(sum(results), 1)
        self.assertEqual(len(self.session.outbox), 1)
        self.assertTrue(confirm(other))
        self.assertEqual(len(self.session.outbox), 2)
