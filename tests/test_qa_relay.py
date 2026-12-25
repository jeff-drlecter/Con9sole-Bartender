"""Replay the normal QA slash menu, component clicks and voice events through discord.py."""
import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import discord

from features.qa_layout import ACTIVE_CATEGORY_ID, CHAT_CATEGORY_ID, GUILD_ID, HUBS
from features.qa_relay import CHAT, HUB, Relay, STALE, BUSY
from features.qa_relay_ui import view
from tests import test_qa_gateway as fixtures


real_send = discord.TextChannel.send
real_edit = discord.PartialMessage.edit


def click(action, target, message=None, who=fixtures.USER, chat=CHAT):
    private = action in ("open", "confirm")
    rows = view(action, target, who if private else 0).to_components()
    if message is None:
        message = discord.utils.time_snowflake(discord.utils.utcnow())
    source = dict(id=str(message), channel_id=str(chat), author=fixtures.account(fixtures.BOT),
                  type=0, flags=64 if private else 4096, content="", components=rows, attachments=[],
                  embeds=[], edited_timestamp=None, mention_everyone=False, mentions=[], mention_roles=[],
                  pinned=False, tts=False)
    return dict(fixtures.menu(), member=fixtures.member(who), type=3, message=source,
                data=dict(component_type=2, custom_id=rows[0]["components"][0]["custom_id"]),
                channel=dict(id=str(chat), type=0))


class TestRelay(unittest.IsolatedAsyncioTestCase):
    drain = fixtures.QATests.drain

    async def asyncSetUp(self):
        await fixtures.QATests.asyncSetUp(self)
        self.chat_access(True)
        self.relay = self.qa.relay
        self.chat = self.guild.get_channel(CHAT)
        self.bot.http.create_channel = AsyncMock(side_effect=self.create)
        self.ids = iter((701, 702, 703))
        self.send = self.enterContext(patch.object(discord.TextChannel, "send", new_callable=AsyncMock))
        self.send.side_effect = [NS(channel=self.chat, author=self.guild.me, id=i) for i in (801, 802)]
        self.edit = self.enterContext(patch.object(discord.PartialMessage, "edit", new_callable=AsyncMock))
        self.private = self.enterContext(patch.object(discord.Interaction, "edit_original_response",
                                                     new_callable=AsyncMock))
        self.defer = self.enterContext(patch.object(discord.InteractionResponse, "defer", new_callable=AsyncMock))
        self.reply = self.enterContext(patch.object(discord.InteractionResponse, "send_message",
                                                   new_callable=AsyncMock))
        self.enterContext(patch.object(Relay, "_watch"))  # drive the exact same tick explicitly

    def chat_access(self, enabled):
        payload = fixtures.channel(CHAT, "chat", 0, CHAT_CATEGORY_ID)
        if enabled:
            payload["permission_overwrites"].append(dict(type=1, id=str(fixtures.BOT),
                allow=str(discord.Permissions(send_messages=True).value), deny="0"))
        self.parsers["CHANNEL_UPDATE"](dict(payload, guild_id=str(GUILD_ID)))

    def create(self, gid, kind, **kwargs):
        self.assertEqual(gid, GUILD_ID)
        self.assertTrue(kwargs["name"].startswith(HUBS[HUB]))
        return dict(fixtures.channel(next(self.ids), kwargs["name"], parent=ACTIVE_CATEGORY_ID),
                    permission_overwrites=kwargs["permission_overwrites"])

    async def dispatch(self, payload):
        self.parsers["INTERACTION_CREATE"](payload)
        await self.drain()
        self.assertTrue(self.qa.enabled)

    async def voice(self, cid):
        self.parsers["VOICE_STATE_UPDATE"](dict(guild_id=str(GUILD_ID), user_id=str(fixtures.USER),
            channel_id=str(cid) if cid else None, session_id="fixture"))
        await self.drain()

    async def live(self, room):
        await self.voice(room)
        await self.relay.tick(self.guild)
        self.relay.since[room, fixtures.USER] -= 31
        await self.relay.tick(self.guild)

    async def first(self):
        await self.dispatch(click("open", CHAT))
        await self.live(701)
        await self.voice(None)
        await self.relay.tick(self.guild)
        self.assertIn("等你接棒", self.edit.await_args.kwargs["content"])

    async def test_gateway_to_two_calls_and_recovery(self):
        await self.dispatch(dict(fixtures.menu(), channel=dict(id=str(CHAT), type=0)))
        self.assertTrue(self.reply.await_args.kwargs["ephemeral"])
        self.assertEqual([b.label for b in self.reply.await_args.kwargs["view"].children], ["開房", "接棒示範"])
        await self.first()
        self.assertTrue(self.send.await_args.kwargs["silent"])
        self.assertEqual(self.send.await_args.kwargs["allowed_mentions"].to_dict()["parse"], [])
        await self.dispatch(click("take", 701, 999))
        self.assertEqual(self.private.await_args.kwargs["content"], STALE)
        await self.dispatch(click("take", 701, 801))
        self.assertIn("確認接棒", self.private.await_args.kwargs["view"].children[0].label)
        self.assertEqual(self.bot.http.create_channel.await_count, 1)
        other = 144
        self.parsers["GUILD_MEMBER_ADD"](dict(fixtures.member(other), guild_id=str(GUILD_ID)))
        await self.dispatch(click("take", 701, 801, other))
        await self.dispatch(click("confirm", 701, who=other))
        await self.dispatch(click("confirm", 701))
        self.assertEqual(self.private.await_args.kwargs["content"], BUSY)
        self.assertEqual(self.bot.http.create_channel.await_count, 2)
        self.parsers["VOICE_STATE_UPDATE"](dict(guild_id=str(GUILD_ID), user_id=str(other),
            channel_id="702", session_id="second"))
        await self.drain()
        await self.relay.tick(self.guild)
        self.relay.since[702, other] -= 31
        await self.relay.tick(self.guild)
        self.assertIn("fixture144 接咗棒", self.edit.await_args.kwargs["content"])
        self.assertEqual(self.send.await_count, 2)
        await self.dispatch(click("join", 702, 802))
        self.assertIn("<#702>", self.private.await_args.kwargs["content"])
        self.relay.pause()
        await self.relay.ready(self.guild, lambda: True)
        await self.dispatch(click("follow", 701, 801))
        self.assertIn(f"/{CHAT}/802", self.private.await_args.kwargs["content"])
        await self.dispatch(click("confirm", 701))
        self.assertEqual(self.bot.http.create_channel.await_count, 2)
        self.assertTrue(all(c.kwargs["thinking"] and c.kwargs["ephemeral"] for c in self.defer.await_args_list))
        self.state.dispatch.assert_not_called()

    async def test_tft_only_and_lost_permissions(self):
        await self.dispatch(fixtures.menu())
        self.assertEqual([b.label for b in self.reply.await_args.kwargs["view"].children], ["開房"])
        await self.dispatch(click("open", fixtures.MENU_CHANNEL_ID, chat=fixtures.MENU_CHANNEL_ID))
        await self.dispatch(click("open", CHAT, 101))
        self.assertEqual(self.private.await_args.kwargs["content"], STALE)
        self.chat_access(False)
        await self.dispatch(click("open", CHAT))
        self.bot.http.create_channel.assert_not_awaited()
        self.chat_access(True)
        await self.dispatch(click("open", CHAT))
        await self.voice(701)
        await self.relay.tick(self.guild)
        self.relay.since[701, fixtures.USER] -= 31
        self.chat_access(False)
        await self.relay.tick(self.guild)
        self.send.assert_not_awaited()

    async def test_continuous_owner_only_no_unknown_retry(self):
        await self.dispatch(click("open", CHAT))
        await self.voice(701)
        await self.relay.tick(self.guild)
        self.relay.since[701, fixtures.USER] -= 31
        await self.voice(None)
        await self.voice(701)
        await self.relay.tick(self.guild)
        self.send.assert_not_awaited()
        self.relay.since[701, fixtures.USER] -= 31
        self.send.side_effect = OSError
        await self.relay.tick(self.guild)
        self.relay.pause()
        await self.relay.ready(self.guild, lambda: True)
        await self.relay.tick(self.guild)
        self.send.assert_awaited_once()
        self.edit.assert_not_awaited()

    async def test_expire_only_after_confirmed_cleanup(self):
        await self.first()
        other = 144
        self.parsers["GUILD_MEMBER_ADD"](dict(fixtures.member(other), guild_id=str(GUILD_ID)))
        deleting, complete = asyncio.Event(), asyncio.Event()

        async def delete(*args, **kwargs):
            deleting.set()
            await complete.wait()

        self.bot.http.delete_channel = AsyncMock(side_effect=delete)
        with patch("features.qa_rooms.EMPTY_SECONDS", 0):
            await self.dispatch(click("confirm", 701, who=other))
            await asyncio.wait_for(deleting.wait(), timeout=2)
            await self.relay.tick(self.guild)
            self.assertIsNotNone(self.relay.successor(701))
            complete.set()
            async with self.qa.rooms._lock:
                self.assertFalse(self.qa.rooms.reserved(self.guild, other))
        await self.relay.tick(self.guild)
        self.assertIsNone(self.relay.successor(701))
        self.assertEqual(self.send.await_count, 1)
        self.assertEqual(self.edit.await_count, 1)

    async def test_concurrent_confirmations_and_role_revocation(self):
        await self.first()
        for other in (144, 145):
            self.parsers["GUILD_MEMBER_ADD"](dict(fixtures.member(other), guild_id=str(GUILD_ID)))
            await self.dispatch(click("take", 701, 801, other))
        for other in (144, 145):
            self.parsers["INTERACTION_CREATE"](click("confirm", 701, who=other))
        await self.drain()
        self.assertEqual(self.bot.http.create_channel.await_count, 2)
        self.assertEqual(len(self.relay.sessions), 2)
        winner = self.relay.successor(701).owner
        self.parsers["VOICE_STATE_UPDATE"](dict(guild_id=str(GUILD_ID), user_id=str(winner),
            channel_id="702", session_id="second"))
        await self.drain()
        await self.relay.tick(self.guild)
        self.relay.since[702, winner] -= 31
        self.parsers["GUILD_MEMBER_UPDATE"](dict(fixtures.member(winner), guild_id=str(GUILD_ID), roles=[]))
        await self.relay.tick(self.guild)
        self.assertEqual(self.send.await_count, 1)
        self.assertEqual(self.edit.await_count, 1)

    async def test_real_discord_message_encoding_without_transport(self):
        await self.dispatch(click("open", CHAT))
        await self.voice(701)
        with patch.object(discord.TextChannel, "send", real_send), patch.object(
                discord.PartialMessage, "edit", real_edit):
            result = click("join", 701, 801)["message"]
            self.bot.http.send_message = AsyncMock(return_value=result)
            self.bot.http.edit_message = AsyncMock(return_value=click("take", 701, 801)["message"])
            await self.relay.tick(self.guild)
            self.relay.since[701, fixtures.USER] -= 31
            await self.relay.tick(self.guild)
            sent = self.bot.http.send_message.await_args
            self.assertEqual(sent.args[0], CHAT)
            self.assertEqual(sent.kwargs["params"].payload["flags"] & 4096, 4096)
            self.assertEqual(sent.kwargs["params"].payload["allowed_mentions"]["parse"], [])
            await self.voice(None)
            await self.relay.tick(self.guild)
            edited = self.bot.http.edit_message.await_args
            self.assertEqual(edited.args[:2], (CHAT, 801))
            self.assertEqual(edited.kwargs["params"].payload["components"][0]["components"][0]["label"],
                             "接棒開 Call")

    async def test_transient_empty_and_revoked_host_never_redrawn(self):
        await self.dispatch(click("open", CHAT))
        await self.live(701)
        self.parsers["GUILD_MEMBER_UPDATE"](dict(fixtures.member(fixtures.USER), guild_id=str(GUILD_ID),
                                                 roles=[], nick="Revoked"))
        await self.voice(None)
        await self.voice(701)
        await self.relay.tick(self.guild)
        self.edit.assert_awaited_once()
        self.assertNotIn("Revoked", self.edit.await_args.kwargs["content"])
        self.assertIn("隊友 開 Call", self.edit.await_args.kwargs["content"])

    async def test_restore_unsent_edit_only(self):
        await self.dispatch(click("open", CHAT))
        await self.live(701)
        self.chat_access(False)
        await self.voice(None)
        await self.relay.tick(self.guild)
        self.edit.assert_not_awaited()
        self.assertTrue(self.relay.ticket(701).pending)
        self.relay.pause()
        self.chat_access(True)
        await self.relay.ready(self.guild, lambda: True)
        self.edit.side_effect = OSError
        await self.relay.tick(self.guild)
        await self.relay.tick(self.guild)
        self.edit.assert_awaited_once()
        self.assertFalse(self.relay.ticket(701).pending)

    async def test_unresolved_member_role_blocks_publication(self):
        await self.dispatch(click("open", CHAT))
        await self.voice(701)
        await self.relay.tick(self.guild)
        self.relay.since[701, fixtures.USER] -= 31
        other = fixtures.member(fixtures.USER)
        other["roles"].append("713")
        self.parsers["GUILD_MEMBER_UPDATE"](dict(other, guild_id=str(GUILD_ID)))
        await self.relay.tick(self.guild)
        self.send.assert_not_awaited()

    async def test_join_cannot_cross_an_empty_interval_before_tick(self):
        await self.dispatch(click("open", CHAT))
        await self.live(701)
        await self.voice(None)
        await self.voice(701)
        await self.dispatch(click("join", 701, 801))
        self.assertNotIn("<#701>", self.private.await_args.kwargs["content"])

    async def test_room_filled_while_saving_receipt(self):
        save = self.relay.save

        async def filled(guild):
            await save(guild)
            if self.relay.sessions[-1].room:
                room = guild.get_channel(701)
                room.user_limit = 1
                self.parsers["GUILD_MEMBER_ADD"](dict(fixtures.member(144), guild_id=str(GUILD_ID)))
                self.parsers["VOICE_STATE_UPDATE"](dict(guild_id=str(GUILD_ID), user_id="144",
                    channel_id="701", session_id="newcomer"))

        with patch.object(self.relay, "save", side_effect=filled):
            await self.dispatch(click("open", CHAT))
        self.assertNotIn("<#701>", self.private.await_args.kwargs["content"])
