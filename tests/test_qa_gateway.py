"""Replay QA events through the installed SDK parsers. No login or network."""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace as NS
from urllib.parse import urlparse
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

import config
from bot import Bot
from features.qa_guard import single_write, UnsafeWrite
from features.qa_layout import ACTIVE_CATEGORY_ID, GUILD_ID, HUB_CATEGORY_ID, HUBS, MENU_CHANNEL_ID, SAMPLE_IDS

BOT, USER, COMMAND = 101, 102, 103
ACCESS = discord.Permissions(view_channel=True, connect=True, use_application_commands=True)
MANAGE = discord.Permissions(manage_channels=True, move_members=True)


def account(uid):
    return dict(id=str(uid), username=f"fixture{uid}", discriminator="0", avatar=None, bot=uid == BOT)


def member(uid):
    return dict(user=account(uid), roles=["505"] if uid == BOT else [], flags=0,
                permissions=str(ACCESS.value), joined_at="2026-01-01T00:00:00+00:00")


def channel(cid, name, kind=2, parent=None):
    grants = []
    if cid in (HUB_CATEGORY_ID, ACTIVE_CATEGORY_ID) or parent in (HUB_CATEGORY_ID, ACTIVE_CATEGORY_ID):
        grants = [
            dict(id=str(USER), type=1, allow=str(discord.Permissions(connect=True).value), deny="0"),
            dict(id=str(BOT), type=1, allow=str((MANAGE | ACCESS).value), deny="0"),
        ]
    return dict(id=str(cid), name=name, type=kind, position=1, parent_id=parent,
                bitrate=64000, user_limit=0, permission_overwrites=grants)


def snapshot():
    return dict(id=str(GUILD_ID), owner_id="104", member_count=2, voice_states=[],
                members=[member(BOT), member(USER)],
                roles=[dict(id=str(GUILD_ID), name="@everyone", permissions=str(discord.Permissions(view_channel=True).value)),
                       dict(id="505", name="qa", permissions="0")],
                channels=[channel(MENU_CHANNEL_ID, "general", 0),
                          channel(HUB_CATEGORY_ID, "開個 Call", 4),
                          channel(ACTIVE_CATEGORY_ID, "🟢｜進行中", 4),
                          *[channel(i, game + " 開房", parent=HUB_CATEGORY_ID) for i, game in HUBS.items()],
                          channel(min(SAMPLE_IDS), "⚽ FC27｜小隊 1", parent=ACTIVE_CATEGORY_ID)])


def menu():
    return dict(guild_id=str(GUILD_ID), application_id=str(BOT), type=2, id="901",
                version=1, token="synthetic", attachment_size_limit=1000, member=member(USER),
                data=dict(type=1, name="menu", id=str(COMMAND)),
                channel=dict(id=str(MENU_CHANNEL_ID), type=0))


class QATests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        with patch("bot.DATA_DIR", self.root):
            self.bot = Bot()
        self.addAsyncCleanup(self.bot.close)
        await self.bot._async_setup_hook()
        self.state = self.bot._connection
        self.state.user = discord.ClientUser(state=self.state, data=account(BOT))
        self.state.application_id = BOT
        self.qa = self.bot.qa
        self.bot.http.upsert_guild_command = AsyncMock(return_value=dict(
            guild_id=str(GUILD_ID), id=str(COMMAND), application_id=str(BOT), type=1, name="menu"))
        self.state.dispatch = Mock()
        self.parsers = self.state.parsers
        self.bot._ready.set()
        self.qa.lifecycle("ready")
        self.parsers["GUILD_CREATE"](snapshot())
        await self.drain()
        self.assertTrue(self.qa.enabled)
        self.guild = self.qa.state._get_guild(GUILD_ID)

    async def drain(self):
        for task in tuple(self.qa.tasks):
            await task

    async def test_only_the_qa_command_is_registered_and_private(self):
        self.bot.http.upsert_guild_command.assert_awaited_once_with(
            BOT, GUILD_ID, {"name": "menu", "type": 1, "description": "QA 私人選單・開個 Call 同進行中"})
        with patch.object(discord.InteractionResponse, "send_message", new_callable=AsyncMock) as send:
            self.parsers["INTERACTION_CREATE"](menu())
            await self.drain()
            send.assert_awaited_once()
            self.assertTrue(send.await_args.kwargs["ephemeral"])
            text = send.await_args.args[0]
            self.assertEqual(text.count("<#"), 11)
            for cid in HUBS:
                self.assertIn(f"<#{cid}>", text)
            for cid in SAMPLE_IDS:
                self.assertNotIn(str(cid), text)
            self.assertIn("暫時冇可加入", text)
        self.state.dispatch.assert_not_called()
        self.assertIsNone(self.bot.get_guild(GUILD_ID))
        self.assertIsNone(self.bot.get_channel(MENU_CHANNEL_ID))

    async def test_no_production_components_or_unapproved_commands(self):
        with (patch.object(self.bot.tree, "_from_interaction") as tree,
              patch.object(self.state._view_store, "dispatch_view") as view,
              patch.object(self.state._view_store, "dispatch_modal") as modal,
              patch.object(discord.InteractionResponse, "send_message", new_callable=AsyncMock) as send):
            for changes in (dict(type=3), dict(type=5), dict(type=4), dict(application_id="502"),
                            dict(channel={"id": "105"}), dict(member=member(BOT)),
                            dict(data=dict(type=1, name="menu", id="107")),
                            dict(data=dict(type=1, name="levels", id=str(COMMAND)))):
                self.parsers["INTERACTION_CREATE"](dict(menu(), **changes))
            await self.drain()
            for call in (tree, view, modal, send, self.state.dispatch):
                call.assert_not_called()

    async def test_production_and_qa_user_caches_do_not_overlap(self):
        prod = self.state._add_guild_from_data(dict(snapshot(), id=str(config.GUILD_ID), channels=[]))
        update = dict(member(USER), guild_id=str(GUILD_ID))
        update["user"]["username"] = "fixture_changed"
        self.parsers["GUILD_MEMBER_UPDATE"](update)
        self.assertEqual(self.guild.get_member(USER).name, "fixture_changed")
        self.assertEqual(prod.get_member(USER).name, "fixture102")
        self.state.dispatch.assert_not_called()
        self.parsers["GUILD_MEMBER_UPDATE"](dict(update, guild_id=str(config.GUILD_ID)))
        self.assertEqual(prod.get_member(USER).name, "fixture_changed")
        self.assertIn("user_update", [c.args[0] for c in self.state.dispatch.call_args_list])

    async def test_ready_filters_only_qa_and_keeps_original_frame(self):
        forward = Mock()
        live = {"id": str(config.GUILD_ID)}
        data = {"guilds": [live, {"id": str(GUILD_ID)}]}
        self.qa.route("READY", forward, data)
        forward.assert_called_once_with({"guilds": [live]})
        self.assertEqual(len(data["guilds"]), 2)
        self.assertFalse(self.qa.enabled)
        self.assertIsNone(self.qa.state._get_guild(GUILD_ID))
        self.assertFalse(self.bot.guilds)

    async def test_qa_never_sends_chat_to_production(self):
        for event in ("MESSAGE_CREATE", "MESSAGE_UPDATE", "MESSAGE_DELETE", "MESSAGE_REACTION_ADD",
                      "PRESENCE_UPDATE", "GUILD_AUDIT_LOG_ENTRY_CREATE", "THREAD_CREATE", "INVITE_CREATE"):
            self.parsers[event]({"guild_id": str(GUILD_ID)})
        self.state.dispatch.assert_not_called()
        for gid in (None, config.GUILD_ID):
            frame = {"guild_id": gid}
            forward = Mock()
            self.qa.route("MESSAGE_CREATE", forward, frame)
            forward.assert_called_once_with(frame)

    async def test_real_voice_entry_and_private_menu_then_revocation(self):
        hub = next(iter(HUBS))
        room = channel(999, "⚽ FC27｜小隊 2", parent=ACTIVE_CATEGORY_ID)
        self.bot.http.create_channel = AsyncMock(return_value=room)
        self.bot.http.edit_member = AsyncMock(return_value=member(USER))
        def join(cid):
            self.parsers["VOICE_STATE_UPDATE"](dict(guild_id=str(GUILD_ID), user_id=str(USER),
                                                    channel_id=str(cid), session_id="fixture"))
        join(hub)
        await self.drain()
        self.assertEqual(self.bot.http.create_channel.await_args.args[0], GUILD_ID)
        self.assertEqual(int(self.bot.http.create_channel.await_args.kwargs["parent_id"]), ACTIVE_CATEGORY_ID)
        self.bot.http.edit_member.assert_awaited_once()
        self.assertEqual(self.bot.http.edit_member.await_args.args[:2], (GUILD_ID, USER))
        join(999)
        await self.drain()
        with patch.object(discord.InteractionResponse, "send_message", new_callable=AsyncMock) as send:
            self.parsers["INTERACTION_CREATE"](menu())
            await self.drain()
            self.assertIn("<#999>", send.await_args.args[0])
            self.parsers["CHANNEL_UPDATE"](dict(room, guild_id=str(GUILD_ID), permission_overwrites=[
                dict(id=str(USER), type=1, allow="0", deny=str(ACCESS.value))]))
            self.parsers["INTERACTION_CREATE"](menu())
            await self.drain()
            self.assertNotIn("<#999>", send.await_args.args[0])
        self.state.dispatch.assert_not_called()
        self.assertEqual([p.name for p in self.root.iterdir()], ["qa-bartender"])

    async def test_pause_resume_and_guild_removal(self):
        self.qa.lifecycle("disconnect")
        self.assertFalse(self.qa.enabled)
        self.qa.lifecycle("resumed")
        await self.drain()
        self.assertTrue(self.qa.enabled)
        self.parsers["GUILD_DELETE"]({"id": str(GUILD_ID)})
        self.assertFalse(self.qa.enabled)
        self.assertIsNone(self.qa.state._get_guild(GUILD_ID))
        self.state.dispatch.assert_not_called()

    async def test_reconnect_during_registration_cannot_arm_old_session(self):
        self.parsers["GUILD_DELETE"]({"id": str(GUILD_ID)})
        release = asyncio.Event()
        original = self.bot.http.upsert_guild_command.return_value

        async def late(*args):
            await release.wait()
            return original

        self.bot.http.upsert_guild_command.side_effect = late
        self.parsers["GUILD_CREATE"](snapshot())
        await asyncio.sleep(0)
        self.bot.dispatch("disconnect")
        release.set()
        await self.drain()
        self.assertFalse(self.qa.enabled)
        self.assertIsNone(self.qa.command_id)

    async def test_incomplete_snapshot_or_wrong_command_receipt_blocks_start(self):
        self.parsers["GUILD_DELETE"]({"id": str(GUILD_ID)})
        bad = snapshot()
        del bad["voice_states"]
        self.parsers["GUILD_CREATE"](bad)
        await self.drain()
        self.assertFalse(self.qa.enabled)
        self.bot.http.upsert_guild_command.return_value["guild_id"] = str(config.GUILD_ID)
        self.parsers["GUILD_CREATE"](snapshot())
        await self.drain()
        self.assertFalse(self.qa.enabled)
        self.state.dispatch.assert_not_called()

    async def test_offline_qa_does_not_block_following_production_event(self):
        with self.assertLogs("features.qa_gateway", level="WARNING"):
            self.parsers["CHANNEL_CREATE"]({"guild_id": str(GUILD_ID)})
        self.assertFalse(self.qa.enabled)
        self.parsers["MESSAGE_DELETE"](dict(guild_id=str(config.GUILD_ID), channel_id="123", id="234"))
        self.state.dispatch.assert_called_once()
        self.assertEqual(self.state.dispatch.call_args.args[0], "raw_message_delete")
        self.assertEqual(self.state.dispatch.call_args.args[1].guild_id, config.GUILD_ID)

    async def test_admin_bot_rejected_and_no_replay_of_other_hubs(self):
        self.bot.http.create_channel = AsyncMock()
        old = channel(567, "開一個小隊 call", parent=HUB_CATEGORY_ID)
        self.parsers["CHANNEL_CREATE"](dict(old, guild_id=str(GUILD_ID)))
        self.parsers["VOICE_STATE_UPDATE"](dict(guild_id=str(GUILD_ID), user_id=str(USER), channel_id="567"))
        await self.drain()
        self.bot.http.create_channel.assert_not_called()
        self.parsers["GUILD_CREATE"](dict(snapshot(), owner_id=str(BOT)))
        await self.drain()
        self.assertFalse(self.qa.enabled)
        self.state.dispatch.assert_not_called()

    async def test_explicit_single_member_and_category_revocation(self):
        outsider = member(333)
        self.parsers["GUILD_MEMBER_ADD"](dict(outsider, guild_id=str(GUILD_ID)))
        self.bot.http.create_channel = AsyncMock()
        with patch.object(discord.InteractionResponse, "send_message", new_callable=AsyncMock) as send:
            self.parsers["INTERACTION_CREATE"](dict(menu(), member=outsider))
            for changes in ([], [dict(id="333", type=1, allow=str(ACCESS.value), deny="0")]):
                category = channel(ACTIVE_CATEGORY_ID, "🟢｜進行中", 4)
                if changes:
                    category["permission_overwrites"].extend(changes)
                else:
                    category["permission_overwrites"].clear()
                self.parsers["CHANNEL_UPDATE"](dict(category, guild_id=str(GUILD_ID)))
                self.parsers["INTERACTION_CREATE"](menu())
                self.parsers["VOICE_STATE_UPDATE"](dict(guild_id=str(GUILD_ID), user_id=str(USER),
                                                        channel_id=str(next(iter(HUBS)))))
                await self.drain()
                self.parsers["VOICE_STATE_UPDATE"](dict(guild_id=str(GUILD_ID), user_id=str(USER), channel_id=None))
                await self.drain()
            send.assert_not_awaited()
            self.bot.http.create_channel.assert_not_awaited()

    async def test_broad_guild_grants_do_not_arm_qa(self):
        for scope in ("manage_channels", "move_members", "manage_roles", "manage_guild", "administrator"):
            data = snapshot()
            data["roles"][1]["permissions"] = str(discord.Permissions(**{scope: True}).value)
            self.parsers["GUILD_CREATE"](data)
            await self.drain()
            self.assertFalse(self.qa.enabled, scope)

    async def test_unknown_voice_state_stops_until_complete_snapshot(self):
        unknown = dict(guild_id=str(GUILD_ID), user_id=str(USER), channel_id="99999")
        with self.assertLogs("features.qa_gateway", level="WARNING"):
            self.parsers["VOICE_STATE_UPDATE"](unknown)
        self.assertFalse(self.qa.enabled)
        self.assertIsNone(self.qa.state._get_guild(GUILD_ID))
        with self.assertLogs("features.qa_gateway", level="WARNING"):
            self.parsers["GUILD_CREATE"](dict(snapshot(), voice_states=[unknown]))
        await self.drain()
        self.assertFalse(self.qa.enabled)
        self.parsers["GUILD_CREATE"](snapshot())
        await self.drain()
        self.assertTrue(self.qa.enabled)

    async def test_502_and_socket_retries_are_stopped_before_second_write(self):
        http = self.bot.http
        http._global_over = asyncio.Event()
        http._global_over.set()
        trace = http.http_trace
        trace.freeze()
        requests = []

        @asynccontextmanager
        async def request(method, url, **kwargs):
            params = NS(method=method, url=urlparse(url))
            await trace.on_request_start.send(None, None, params)
            await trace.on_request_headers_sent.send(None, None, params)
            requests.append(params)
            yield NS(status=502, headers={}, text=AsyncMock(return_value="fixture"))

        for method, route in [("POST", "/guilds/{guild_id}/channels"),
                              ("PATCH", "/guilds/{guild_id}/members/102"),
                              ("DELETE", "/channels/999")]:
            target = discord.http.Route(method, route, guild_id=GUILD_ID)
            requests.clear()
            with (patch.object(http, "_HTTPClient__session", NS(request=request)),
                  patch("discord.http.asyncio.sleep", new_callable=AsyncMock),
                  single_write(method, route.format(guild_id=GUILD_ID), lambda: True)):
                with self.assertRaises(UnsafeWrite):
                    await http.request(target)
                self.assertEqual(len(requests), 1)
                with self.assertRaises(UnsafeWrite):
                    await trace.on_request_headers_sent.send(None, None, requests[0])
            await trace.on_request_start.send(None, None, requests[0])  # unrelated tasks unaffected

    async def test_recheck_just_before_transport(self):
        trace = self.bot.http.http_trace
        trace.freeze()
        params = NS(method="DELETE", url=urlparse("https://example.invalid/channels/999"))
        empty = True
        with single_write("DELETE", "/channels/999", lambda: empty):
            await trace.on_request_start.send(None, None, params)
            empty = False
            with self.assertRaises(UnsafeWrite):
                await trace.on_request_headers_sent.send(None, None, params)

    async def test_visit_during_pending_delete_restarts_full_idle_period(self):
        hub = next(iter(HUBS))
        self.bot.http.create_channel = AsyncMock(return_value=channel(
            999, "⚽ FC27｜小隊 2", parent=ACTIVE_CATEGORY_ID))
        self.bot.http.edit_member = AsyncMock(return_value=member(USER))
        trace = self.bot.http.http_trace
        trace.freeze()
        attempts = []

        def voice(cid):
            self.parsers["VOICE_STATE_UPDATE"](dict(guild_id=str(GUILD_ID), user_id=str(USER),
                                                    channel_id=cid, session_id="fixture"))

        async def pending_delete(*args, **kwargs):
            params = NS(method="DELETE", url=urlparse("https://example.invalid/channels/999"))
            await trace.on_request_start.send(None, None, params)
            voice("999")
            voice(None)
            await trace.on_request_headers_sent.send(None, None, params)
            attempts.append(999)

        self.bot.http.delete_channel = AsyncMock(side_effect=pending_delete)
        voice(str(hub))
        await self.drain()
        voice("999")
        await self.drain()
        voice(None)
        await self.drain()
        old = self.qa.rooms._timers[999]
        with (patch("features.qa_rooms.EMPTY_SECONDS", 0),
              self.assertLogs("features.qa_rooms", level="WARNING")):
            old.cancel()
            record = self.qa.rooms._rooms[USER]
            self.qa.rooms._watch(self.guild, record)
            await self.qa.rooms._timers[999]
        await self.drain()
        self.assertEqual(attempts, [])
        self.assertIn(999, self.qa.rooms._timers)
        self.assertFalse(self.qa.rooms._timers[999].done())
