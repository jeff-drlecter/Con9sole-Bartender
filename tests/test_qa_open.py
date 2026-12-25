"""Replay the isolated QA /menu, its rendered buttons and /開房 without logging in."""
import unittest
from copy import deepcopy
from unittest.mock import AsyncMock, Mock, patch

import discord

from features import qa_open, qa_relay
from features.qa_layout import ACTIVE_CATEGORY_ID, CHAT_CATEGORY_ID, CHAT_HUBS, GAME_ROLES, GUILD_ID, HUBS
from tests import test_qa_gateway as fixtures
from tests import test_qa_relay as relay_fixtures

CHAT, HUB = next(iter(CHAT_HUBS.items()))


class TestOpen(unittest.IsolatedAsyncioTestCase):
    drain = fixtures.QATests.drain
    dispatch = relay_fixtures.TestRelay.dispatch
    chat_access = relay_fixtures.TestRelay.chat_access

    async def asyncSetUp(self):
        await fixtures.QATests.asyncSetUp(self)
        self.chat_access(True)
        self.bot.http.create_channel = AsyncMock(side_effect=self.create)
        self.bot.http.edit_member = AsyncMock()
        self.public = self.enterContext(patch.object(discord.TextChannel, "send", new_callable=AsyncMock))
        self.edit = self.enterContext(patch.object(discord.Interaction, "edit_original_response",
                                                  new_callable=AsyncMock))
        self.reply = self.enterContext(patch.object(discord.InteractionResponse, "send_message",
                                                   new_callable=AsyncMock))
        self.defer = self.enterContext(patch.object(discord.InteractionResponse, "defer", new_callable=AsyncMock))

    def create(self, guild, kind, **kwargs):
        self.assertEqual(guild, GUILD_ID)
        self.assertEqual(int(kwargs["parent_id"]), ACTIVE_CATEGORY_ID)
        return dict(fixtures.channel(700 + self.bot.http.create_channel.await_count, kwargs["name"],
                                     parent=ACTIVE_CATEGORY_ID), permission_overwrites=kwargs["permission_overwrites"])

    async def menu(self, chat=CHAT, person=None):
        event = dict(fixtures.menu(), channel=dict(id=str(chat), type=0))
        if person is not None:
            event["member"] = person
        self.reply.reset_mock()
        await self.dispatch(event)
        self.reply.assert_awaited_once()
        options = self.reply.await_args.kwargs
        self.assertTrue(options["ephemeral"])
        self.assertEqual(options["allowed_mentions"].to_dict()["parse"], [])
        return options.get("view")

    async def click(self, chat=CHAT, person=None):
        view = await self.menu(chat, person)
        self.assertTrue(view.is_finished())
        self.assertFalse(view.is_dispatching())
        rows = view.to_components()
        [button] = [b for b in rows[0]["components"] if b["label"] == "開房"]
        self.assertLessEqual(len(button["custom_id"]), 100)
        event = relay_fixtures.click("open", chat, chat=chat)
        if person is not None:
            event["member"] = person
        event["message"]["components"] = rows
        event["data"]["custom_id"] = button["custom_id"]
        return event

    async def test_all_chats_share_the_slash_lock_without_moves_mentions_or_relay(self):
        for i, (chat, hub) in enumerate(CHAT_HUBS.items()):
            # All source channels have the same name and category, and no hub shares it.
            person = dict(fixtures.member(600 + i), roles=[str(GAME_ROLES[hub])])
            self.parsers["GUILD_MEMBER_ADD"](dict(person, guild_id=str(GUILD_ID)))
            event = await self.click(chat, person)
            self.assertIn(HUBS[hub], self.reply.await_args.args[0])
            for command in (event, dict(fixtures.opening(chat), member=person), event):
                self.parsers["INTERACTION_CREATE"](command)
            await self.drain()
            self.assertEqual(self.bot.http.create_channel.await_count, i + 1)
            payload = self.bot.http.create_channel.await_args.kwargs
            self.assertTrue(payload["name"].startswith(HUBS[hub] + "｜小隊 "))
            self.assertEqual({int(x["id"]) for x in payload["permission_overwrites"]},
                             {fixtures.BOT, GUILD_ID, GAME_ROLES[hub]})
            self.assertEqual(self.edit.await_count, 3 * (i + 1))
            for call in self.edit.await_args_list[-3:]:
                self.assertIn(f"<#{701 + i}>", call.kwargs["content"])
                self.assertEqual(call.kwargs["allowed_mentions"].to_dict()["parse"], [])
        self.assertEqual(self.defer.await_count, 33)
        self.assertTrue(all(c.kwargs["thinking"] and c.kwargs["ephemeral"] for c in self.defer.await_args_list))
        self.assertFalse(self.qa.relay.sessions)
        self.public.assert_not_awaited()
        self.bot.http.edit_member.assert_not_awaited()
        self.state.dispatch.assert_not_called()

    async def test_only_explicit_tft_relay_can_opt_in_and_room_button_cannot_reuse_it(self):
        event = await self.click(qa_relay.CHAT)
        buttons = event["message"]["components"][0]["components"]
        self.assertEqual([b["label"] for b in buttons], ["開房", "接棒示範"])
        relay = dict(event, data=dict(event["data"], custom_id=buttons[1]["custom_id"]))
        await self.dispatch(relay)
        self.assertIn("<#701>", self.edit.await_args.kwargs["content"])
        self.assertEqual(len(self.qa.relay.sessions), 1)
        await self.dispatch(event)
        self.assertNotIn("<#", self.edit.await_args.kwargs["content"])
        self.bot.http.create_channel.assert_awaited_once()
        self.public.assert_not_awaited()

    async def test_wrong_source_actor_and_stale_controls_are_rejected(self):
        base = await self.click(qa_relay.CHAT)
        self.parsers["GUILD_MEMBER_ADD"](dict(fixtures.member(205), guild_id=str(GUILD_ID)))
        for field, value in (
            ("application_id", "999"), ("channel.guild_id", "999"), ("channel_id", str(CHAT)),
            ("channel.type", 2), ("member", fixtures.member(205)), ("message.channel_id", str(CHAT)),
            ("message.guild_id", "999"), ("message.author.id", "999"), ("message.flags", 0),
            ("message.webhook_id", "999"), ("message.interaction", dict(user=dict(id="205"))),
            ("message.interaction_metadata", dict(type=3, user=dict(id=str(fixtures.USER)))),
            ("data.custom_id", "other"), ("data.component_type", 3), ("message.components", []),
        ):
            with self.subTest(field=field):
                event = deepcopy(base)
                obj = event
                *path, key = field.split(".")
                for part in path:
                    obj = obj[part]
                obj[key] = value
                await self.dispatch(event)
        other = deepcopy(base)
        other["channel"]["id"] = other["message"]["channel_id"] = str(CHAT)
        await self.dispatch(other)
        for change in (dict(disabled=True), dict(label="開 Call"), dict(custom_id="stale")):
            event = deepcopy(base)
            event["message"]["components"][0]["components"][0].update(change)
            await self.dispatch(event)
        old = deepcopy(base)
        old["message"]["id"] = "123"
        await self.dispatch(old)
        self.assertNotIn("<#", self.edit.await_args.kwargs["content"])
        self.qa.lifecycle("disconnect")
        self.qa.lifecycle("resumed")
        await self.drain()
        await self.dispatch(base)
        self.bot.http.create_channel.assert_not_awaited()
        self.assertFalse(self.qa.relay.sessions)

    async def test_foreign_guild_and_unregistered_twin_chat_cannot_open(self):
        event = await self.click()
        foreign = dict(event, guild_id="999")
        self.assertIsNone(qa_open.parse(foreign, fixtures.BOT, self.qa.menu_session))
        production = Mock()
        # A foreign event must retain its original route, never enter QA.
        with patch.object(self.qa, "_start") as start:
            self.qa.route("INTERACTION_CREATE", production, foreign)
            start.assert_not_called()
        production.assert_called_once_with(foreign)
        twin = fixtures.channel(999, "chat", 0, CHAT_CATEGORY_ID)
        self.parsers["CHANNEL_CREATE"](dict(twin, guild_id=str(GUILD_ID)))
        event["channel"]["id"] = event["message"]["channel_id"] = "999"
        await self.dispatch(event)
        await self.dispatch(fixtures.opening(999))
        self.defer.assert_not_awaited()
        self.bot.http.create_channel.assert_not_awaited()

    async def test_ambiguous_drifted_or_missing_game_role_never_falls_back(self):
        event = await self.click()
        other = qa_relay.HUB
        for mapping, conflict in ((CHAT_HUBS, {qa_relay.CHAT: HUB}), (GAME_ROLES, {other: GAME_ROLES[HUB]})):
            with patch.dict(mapping, conflict):
                self.assertIsNone(await self.menu())
                await self.dispatch(event)
                await self.dispatch(fixtures.opening())
        with patch.dict(CHAT_HUBS, {CHAT: other, qa_relay.CHAT: HUB}):
            await self.dispatch(event)
        self.parsers["GUILD_MEMBER_UPDATE"](dict(fixtures.member(fixtures.USER), guild_id=str(GUILD_ID),
                                                  roles=[str(GAME_ROLES[other])]))
        wrong = dict(fixtures.member(fixtures.USER), roles=[str(GAME_ROLES[other])])
        self.assertIsNone(await self.menu(CHAT, wrong))
        await self.dispatch(dict(event, member=wrong))
        self.defer.assert_not_awaited()
        self.bot.http.create_channel.assert_not_awaited()

    async def test_revoke_during_deferral(self):
        event = await self.click()

        async def revoke(**kwargs):
            self.parsers["GUILD_MEMBER_UPDATE"](dict(fixtures.member(fixtures.USER), guild_id=str(GUILD_ID),
                                                      roles=[]))

        self.defer.side_effect = revoke
        await self.dispatch(event)
        self.defer.assert_awaited_once()
        self.assertNotIn("<#", self.edit.await_args.kwargs["content"])
        self.bot.http.create_channel.assert_not_awaited()

    async def test_private_route_waits_for_tft_receipts_even_after_a_read_failure(self):
        event = await self.click(qa_relay.CHAT)
        with patch.object(self.qa.relay, '_watch'):
            await self.dispatch(relay_fixtures.click('open', qa_relay.CHAT))
            self.assertIn('<#701>', self.edit.await_args.kwargs['content'])
            self.qa.relay.pause()
            self.qa.relay.sessions = []
            await self.dispatch(event)
            self.assertNotIn('<#', self.edit.await_args.kwargs['content'])
            with patch.object(self.qa.relay, '_read', side_effect=ValueError):
                await self.qa.relay.ready(self.guild, lambda: True)
            self.assertIsNone(self.qa.relay.guild)
            await self.dispatch(fixtures.opening(qa_relay.CHAT))
            self.assertNotIn('<#', self.edit.await_args.kwargs['content'])
            await self.qa.relay.ready(self.guild, lambda: True)
            self.assertIs(self.qa.relay.guild, self.guild)
            await self.dispatch(event)
            self.assertNotIn('<#', self.edit.await_args.kwargs['content'])
            self.bot.http.create_channel.assert_awaited_once()
            self.public.assert_not_awaited()

    async def test_old_ambiguous_ticket_does_not_block_a_fresh_private_room(self):
        stale = qa_relay.Session(fixtures.USER, room=688, posting=True, started=10)
        self.qa.relay.sessions.append(stale)
        self.assertFalse(self.qa.rooms.reserved(self.guild, fixtures.USER))
        await self.dispatch(await self.click(qa_relay.CHAT))
        self.assertIn('<#701>', self.edit.await_args.kwargs['content'])
        await self.dispatch(fixtures.opening(qa_relay.CHAT))
        self.assertIn('<#701>', self.edit.await_args.kwargs['content'])
        self.bot.http.create_channel.assert_awaited_once()
        self.assertEqual(self.qa.relay.sessions, [stale])
        self.assertTrue(stale.posting)
        self.public.assert_not_awaited()
