"""Offline Discord SDK permission resolution and TempVC entry-point checks."""
from __future__ import annotations

import asyncio
from copy import copy
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import config
import utils
from cogs.tempvc import TempVC, schedule_delete_if_empty, user_can_run_tempvc
from features import tempvc_storage
from features.central_layout import GAME_CHATS, Game, Layout
from features.central_voice import entry_game, hub_game, room_game
from features.hub_profiles import PROFILES

A = Game(101, 201, 301, "TFT", 401)
B = Game(102, 202, 302, "FC", 402)
LAYOUT = Layout(11, 12, 13, (A, B))


def grant(target, **values):
    allow, deny = discord.PermissionOverwrite(**values).pair()
    return dict(id=target, type=0, allow=allow.value, deny=deny.value)


def voice_grant(target, **changes):
    values = dict(view_channel=True, connect=True, speak=True, send_messages=True, read_message_history=True)
    return grant(target, **(values | changes))


def channel(cid, kind, parent=None, grants=()):
    return dict(id=cid, type=kind, name=f"channel-{cid}", parent_id=parent, position=1,
                permission_overwrites=list(grants), bitrate=64000, user_limit=32)


def member(uid, roles):
    return dict(user=dict(id=uid, username=f"member-{uid}", discriminator="0",
                          bot=uid == 99, avatar=None), roles=roles, flags=0)


class CentralVoiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(tempvc_storage, "STATS_DB", Path(folder) / "voice.db"))
        tempvc_storage.init_tempvc_db()
        self.enterContext(patch.object(utils, "TEMP_VC_IDS", set()))
        self.enterContext(patch.object(utils, "TEMP_VC_CHATS", {}))
        self.enterContext(patch("features.central_layout.PRODUCTION", LAYOUT))
        self.enterContext(patch("cogs.tempvc.record_usage", new_callable=AsyncMock))
        self.enterContext(patch("core.permissions.is_verified_member", return_value=True))
        self.cleanup_room = self.enterContext(patch("cogs.tempvc.schedule_delete_if_empty", new_callable=AsyncMock))
        self.move = self.enterContext(patch.object(discord.Member, "move_to", new_callable=AsyncMock))
        self.state = MagicMock()
        self.state.self_id = self.state.user.id = 99
        self.state.store_user.side_effect = lambda d: discord.User(state=self.state, data=d)
        channels = [channel(cid, 4) for cid in (11, 12, 13, 401, 402)]
        for game in LAYOUT.games:
            channels.append(channel(game.chat_id, 0, 11))
            channels.append(channel(game.hub_id, 2, 12, [
                grant(config.GUILD_ID, view_channel=False, connect=False),
                grant(game.role_id, view_channel=True, connect=True, speak=True),
            ]))
        everyone = discord.Permissions(view_channel=True, connect=True, speak=True)
        self.guild = discord.Guild(state=self.state, data=dict(
            id=config.GUILD_ID, owner_id=9, channels=channels,
            roles=[dict(id=config.GUILD_ID, name="@everyone", permissions=everyone.value),
                   dict(id=301, name="TFT"), dict(id=302, name="FC")],
            members=[member(7, [301, 302]), member(8, []), member(9, []), member(99, [])]))
        self.user = self.guild.get_member(7)
        self.enterContext(patch.object(discord.Guild, "fetch_member", AsyncMock(return_value=self.user)))
        def create(*args, **kwargs):
            payload = self.create_payload(*args, **kwargs)
            while self.guild.get_channel(payload["id"]):
                payload["id"] += 1
            return payload

        self.create = self.state.http.create_channel = AsyncMock(side_effect=create)
        self.cog = TempVC(MagicMock())

    def create_payload(self, guild_id, kind, *, name, parent_id, permission_overwrites, **kwargs):
        row = channel(501, kind, parent_id, permission_overwrites)
        row.update(name=name, user_limit=kwargs["user_limit"])
        return row

    def interaction(self, game=A, uid=7):
        return NS(guild=self.guild, guild_id=self.guild.id, user=self.guild.get_member(uid),
                  channel=self.guild.get_channel(game.chat_id), channel_id=game.chat_id,
                  response=NS(defer=AsyncMock()), edit_original_response=AsyncMock())

    async def join(self, game=A):
        voice = NS(channel=self.guild.get_channel(game.hub_id))
        self.guild._voice_states[7] = voice
        await self.cog.on_voice_state_update(self.user, NS(channel=None), voice)

    def add_bot_role(self, rid=303, *, bot_id=99, managed=True, held=True):
        role = discord.Role(guild=self.guild, state=self.state, data=dict(
            id=rid, name="Bartender", managed=managed, tags=dict(bot_id=str(bot_id))))
        self.guild._add_role(role)
        if held:
            self.guild.me._roles.append(rid)
        return role

    async def test_hidden_hub_with_inherited_connect_and_own_bot_role(self):
        bot_role = self.add_bot_role()
        hub = self.guild.get_channel(A.hub_id)
        outsider = self.guild.get_member(8)
        for connect in (False, None):
            for extra in ([], [grant(bot_role.id, view_channel=True, connect=True, speak=True)],
                          [voice_grant(bot_role.id)]):
                hub._fill_overwrites(dict(permission_overwrites=[
                    grant(config.GUILD_ID, view_channel=False, connect=connect),
                    voice_grant(A.role_id), *extra]))
                self.assertEqual(hub_game(hub), A)
                self.assertFalse(hub.permissions_for(outsider).view_channel)
                self.assertFalse(user_can_run_tempvc(self.interaction(uid=8)))
                self.assertTrue(user_can_run_tempvc(self.interaction()))
        await self.join()
        room = self.guild.get_channel(501)
        self.move.assert_awaited_once()
        self.assertEqual(room_game(room), A)
        self.assertNotIn(bot_role, room.overwrites)
        self.assertTrue(room.permissions_for(outsider).view_channel)
        self.assertFalse(room.permissions_for(outsider).connect)
        self.assertTrue(room.permissions_for(self.user).connect)
        payload = self.create_payload(*self.create.await_args.args, **self.create.await_args.kwargs)
        await self.join(B)
        self.assertEqual(self.move.await_count, 2)
        self.assertEqual(room_game(self.move.await_args.args[0]), B)
        grants = payload["permission_overwrites"]
        room._fill_overwrites(dict(permission_overwrites=[*grants, voice_grant(bot_role.id)]))
        self.assertIsNone(room_game(room))
        room._fill_overwrites(dict(permission_overwrites=[
            grant(config.GUILD_ID, view_channel=True),
            *(g for g in grants if int(g["id"]) != self.guild.id)]))
        self.assertIsNone(room_game(room))

    async def test_hub_rejects_invalid_or_ambiguous_grants(self):
        hub = self.guild.get_channel(A.hub_id)
        self.add_bot_role()
        self.add_bot_role(304, bot_id=100)
        self.add_bot_role(305, managed=False)
        self.add_bot_role(306, held=False)
        self.add_bot_role(307).tags = None
        public = grant(config.GUILD_ID, view_channel=False)
        game = voice_grant(A.role_id)
        bot = voice_grant(303)
        for grants in (
            [public, game, voice_grant(304)], [public, game, voice_grant(305)],
            [public, game, voice_grant(306)], [public, game, voice_grant(999)],
            [public, game, voice_grant(307)], [public, bot],
            [public, game, bot, bot], [public, game, game, bot],
            [public, game, bot, voice_grant(B.role_id)], [public, voice_grant(B.role_id), bot],
            [public, game, bot, dict(grant(8, connect=False), type=1)],
            [public, game, bot, dict(voice_grant(8), type=1)],
            [public, game, voice_grant(303, speak=False)],
            [public, game, voice_grant(303, view_channel=None)],
            [public, game, voice_grant(303, move_members=True)],
            [grant(config.GUILD_ID, view_channel=False, connect=True), game, bot],
            [grant(config.GUILD_ID, connect=False), game, bot],
        ):
            with self.subTest(grants=grants):
                hub._fill_overwrites(dict(permission_overwrites=grants))
                self.assertIsNone(hub_game(hub))
                self.assertFalse(user_can_run_tempvc(self.interaction()))
        self.add_bot_role(308)
        hub._fill_overwrites(dict(permission_overwrites=[public, game, bot]))
        self.assertIsNone(hub_game(hub))
        await self.join()
        self.create.assert_not_awaited()
        self.move.assert_not_awaited()

    async def test_hub_creates_and_moves_only_to_tracked_game_room(self):
        await self.join()
        room = self.guild.get_channel(501)
        self.assertEqual((room.category_id, room.name, room_game(room)), (13, "TFT • 1", A))
        self.assertEqual(self.move.await_args.args, (room,))
        self.assertTrue(room.permissions_for(self.user).connect)
        outsider = room.permissions_for(self.guild.get_member(8))
        self.assertTrue(outsider.view_channel)
        self.assertFalse(outsider.connect)
        self.assertTrue(room.permissions_for(self.guild.me).manage_channels)
        self.assertTrue(room.permissions_for(self.guild.me).connect)
        self.state.http.bulk_channel_update.assert_not_called()
        utils.TEMP_VC_IDS.clear()
        utils.TEMP_VC_CHATS.clear()
        self.assertIsNone(room_game(room))
        await utils.bootstrap_track_temp_vcs(self.guild, name_prefixes=[])
        room.name = "FC • 1"
        self.assertEqual(room_game(room), A)
        self.assertIs(await self.cog.room_for_plan(self.interaction(), before_create=MagicMock()), room)
        self.create.assert_awaited_once()

    async def test_manual_plan_and_hub_cannot_borrow_another_game(self):
        i = self.interaction()
        await TempVC.vc_new.callback(self.cog, i, name="測試", limit=8)
        room = self.guild.get_channel(501)
        self.assertEqual((room.name, room.user_limit), ("TFT • 測試", 8))
        self.assertIn(room.mention, i.edit_original_response.await_args.kwargs["content"])
        attempt = MagicMock()
        self.assertIs(await self.cog.room_for_plan(i, before_create=attempt), room)
        other = self.interaction(B)
        with self.assertRaises(ValueError):
            await self.cog.room_for_plan(other, before_create=attempt)
        await self.cog.menu_entry(other)
        self.assertNotIn(room.mention, other.edit_original_response.await_args.kwargs["content"])
        attempt.assert_not_called()
        self.create.assert_awaited_once()
        await self.join(B)
        self.move.assert_awaited_once()
        self.assertEqual(room_game(self.move.await_args.args[0]), B)
        self.assertEqual(room_game(room), A)

    async def transition(self, channel_id, uid=7):
        event = self.guild._update_voice_state(dict(user_id=str(uid)), channel_id)
        await self.cog.on_voice_state_update(*event)
        return event

    async def music_room(self):
        self.clock = self.enterContext(patch("cogs.tempvc.time", wraps=time))
        self.clock.monotonic.return_value = 10
        self.music = 411916947773587456
        for uid in (self.music, 600):
            data = member(uid, [])
            data["user"]["bot"] = True
            self.guild._add_member(discord.Member(data=data, guild=self.guild, state=self.state))
        await self.transition(A.hub_id)
        await self.transition(501)
        self.room = self.guild.get_channel(501)
        self.orig = self.create.await_args.kwargs["permission_overwrites"]
        self.extra = dict(grant(self.music, connect=True, send_messages=True, embed_links=True), type=1)
        self.delete = self.state.http.delete_channel = AsyncMock()
        self.enterContext(patch("cogs.tempvc.schedule_delete_if_empty", schedule_delete_if_empty))
        self.enterContext(patch.object(utils, "_PENDING_DELETE_TASKS", {}))
        self.addCleanup(utils.cancel_all_delete_tasks)
        self.room._fill_overwrites(dict(permission_overwrites=[*self.orig, self.extra]))
        self.assertIsNone(room_game(self.room))
        await self.transition(501, self.music)
        await self.transition(None)
        self.assertFalse(utils.has_delete_task(501))

    async def restore_room(self):
        previous = copy(self.room)
        self.room._fill_overwrites(dict(permission_overwrites=self.orig))
        await self.cog.on_guild_channel_update(previous, self.room)
        self.assertEqual(room_game(self.room), A)

    async def test_music_exit_before_revocation_starts_one_timer_after_both(self):
        await self.music_room()
        await self.transition(None, self.music)
        self.assertFalse(utils.has_delete_task(501))
        await schedule_delete_if_empty(self.room, force=True)
        self.assertFalse(utils.has_delete_task(501))
        self.clock.monotonic.return_value += 43
        with patch("asyncio.sleep", new_callable=AsyncMock) as wait:
            await self.restore_room()
            await asyncio.gather(utils._PENDING_DELETE_TASKS[501])
            wait.assert_awaited_once_with(77)
        self.delete.assert_awaited_once_with(501, reason="Temp VC idle timeout")
        self.assertFalse(utils.is_temp_vc_id(501))

    async def test_cold_sweep_keeps_ambiguous_game_room(self):
        await self.music_room()
        self.room._fill_overwrites(dict(permission_overwrites=[*self.orig, voice_grant(302)]))
        await self.transition(None, self.music)
        utils.TEMP_VC_IDS.clear()
        utils.TEMP_VC_CHATS.clear()
        await utils.bootstrap_track_temp_vcs(self.guild, name_prefixes=[])
        self.assertEqual(utils.TEMP_VC_CHATS[501], A.chat_id)
        restarted = TempVC(self.cog.bot)
        await restarted._schedule_cleanup(self.room, force=True)
        self.assertFalse(utils.has_delete_task(501))
        self.delete.assert_not_called()

    async def test_music_deny_only_is_not_removal(self):
        await self.music_room()
        deny = dict(grant(self.music, connect=False), type=1)
        self.room._fill_overwrites(dict(permission_overwrites=[*self.orig, deny]))
        await self.transition(None, self.music)
        await self.cog._schedule_cleanup(self.room, force=True)
        self.assertFalse(utils.has_delete_task(501))
        await self.restore_room()
        self.assertTrue(utils.has_delete_task(501))

    async def test_music_leaves_first_then_revoke_after_last_human(self):
        await self.music_room()
        await self.transition(501)
        await self.transition(None, self.music)
        await self.transition(None)
        self.clock.monotonic.return_value += 80
        with patch("asyncio.sleep", new_callable=AsyncMock) as wait:
            await self.restore_room()
            await asyncio.gather(utils._PENDING_DELETE_TASKS[501])
            wait.assert_awaited_once_with(40)
        self.delete.assert_awaited_once()

    async def test_music_human_last_and_sweep_cannot_bypass_gateway_or_binding(self):
        await self.music_room()
        await self.transition(501)
        await self.transition(None, self.music)
        await self.restore_room()
        async def gap(_):
            await self.cog.on_disconnect()
        with patch("asyncio.sleep", side_effect=gap):
            await self.transition(None)
            await asyncio.gather(utils._PENDING_DELETE_TASKS[501])
        await self.cog._schedule_cleanup(self.room, force=True)
        self.assertFalse(utils.has_delete_task(501))
        self.delete.assert_not_called()
        self.room._fill_overwrites(dict(permission_overwrites=[*self.orig, voice_grant(302)]))
        self.cog.bot.get_guild.return_value = self.guild
        await self.cog.on_resumed()
        await self.cog._schedule_cleanup(self.room, force=True)
        self.assertFalse(utils.has_delete_task(501))
        self.delete.assert_not_called()

    async def test_music_guild_gap_discards_credit_before_new_sweep(self):
        await self.music_room()
        self.clock.monotonic.return_value += 80
        await self.cog.on_guild_unavailable(self.guild)
        await self.restore_room()
        await self.transition(None, self.music)
        self.assertFalse(utils.has_delete_task(501))
        with patch("asyncio.sleep", new_callable=AsyncMock) as wait:
            await self.cog.on_guild_available(self.guild)
            await asyncio.gather(utils._PENDING_DELETE_TASKS[501])
            wait.assert_awaited_once_with(120)
        self.delete.assert_awaited_once()

    async def test_music_rapid_reconnect_replaces_live_timer_once(self):
        await self.music_room()
        await self.restore_room()
        await self.transition(None, self.music)
        await asyncio.sleep(0)
        original = utils._PENDING_DELETE_TASKS[501]
        await self.cog.on_disconnect()
        self.cog.bot.get_guild.return_value = self.guild
        await self.cog.on_resumed()
        await asyncio.sleep(0)
        replacement = utils._PENDING_DELETE_TASKS[501]
        self.assertTrue(original.cancelled())
        self.assertIsNot(original, replacement)
        await self.cog.on_guild_unavailable(self.guild)
        with patch("asyncio.sleep", new_callable=AsyncMock) as wait:
            await self.cog.on_guild_available(self.guild)
            await asyncio.gather(utils._PENDING_DELETE_TASKS[501])
            wait.assert_awaited_once_with(120)
        self.assertTrue(replacement.cancelled())
        self.delete.assert_awaited_once()

    async def test_music_reconnect_does_not_cancel_inflight_delete(self):
        await self.music_room()
        await self.restore_room()
        async def reconnect(*args, **kwargs):
            await self.cog.on_disconnect()
            self.cog.bot.get_guild.return_value = self.guild
            await self.cog.on_resumed()
            self.assertIs(utils._PENDING_DELETE_TASKS[501], asyncio.current_task())
        self.delete.side_effect = reconnect
        with patch("asyncio.sleep", new_callable=AsyncMock):
            await self.transition(None, self.music)
            await asyncio.gather(utils._PENDING_DELETE_TASKS[501])
        self.delete.assert_awaited_once()
        self.assertFalse(utils.is_temp_vc_id(501))
        self.assertFalse(self.cog._music_deleting)

    async def test_music_disconnect_during_countdown_blocks_delete(self):
        await self.music_room()
        await self.restore_room()
        async def lose_gateway(_):
            await self.cog.on_disconnect()
        with patch("asyncio.sleep", side_effect=lose_gateway):
            await self.transition(None, self.music)
            await asyncio.gather(utils._PENDING_DELETE_TASKS[501])
        self.delete.assert_not_called()

    async def test_music_disconnect_invalidates_elapsed_time(self):
        await self.music_room()
        self.clock.monotonic.return_value += 180
        await self.cog.on_disconnect()
        self.cog.bot.get_guild.return_value = self.guild
        await self.cog.on_resumed()
        await self.restore_room()
        with patch("asyncio.sleep", new_callable=AsyncMock) as wait:
            await self.transition(None, self.music)
            await asyncio.gather(utils._PENDING_DELETE_TASKS[501])
            wait.assert_awaited_once_with(120)
        self.delete.assert_awaited_once()

    async def test_music_clock_resets_when_someone_returns_before_revocation(self):
        await self.music_room()
        self.clock.monotonic.return_value += 180
        await self.transition(501)
        await self.transition(None)
        await self.restore_room()
        self.clock.monotonic.return_value += 5
        with patch("asyncio.sleep", new_callable=AsyncMock) as wait:
            await self.transition(None, self.music)
            await asyncio.gather(utils._PENDING_DELETE_TASKS[501])
            wait.assert_awaited_once_with(115)
        self.delete.assert_awaited_once()

    async def test_music_timer_stops_on_game_change_or_unavailable_guild(self):
        await self.music_room()
        await self.restore_room()
        def lose_binding(_):
            utils.TEMP_VC_CHATS[501] = B.chat_id
        with patch("asyncio.sleep", side_effect=lose_binding):
            await self.transition(None, self.music)
            await asyncio.gather(utils._PENDING_DELETE_TASKS[501])
        self.delete.assert_not_called()
        utils.TEMP_VC_CHATS[501] = A.chat_id
        await self.transition(501, self.music)
        with patch("asyncio.sleep", side_effect=lambda _: setattr(self.guild, "unavailable", True)):
            await self.transition(None, self.music)
            await asyncio.gather(utils._PENDING_DELETE_TASKS[501])
        self.delete.assert_not_called()
        self.assertTrue(utils.is_temp_vc_id(501))

    async def test_music_revoked_before_exit_then_human_returns(self):
        await self.music_room()
        await self.restore_room()
        self.assertFalse(utils.has_delete_task(501))
        await self.transition(None, self.music)
        self.assertTrue(utils.has_delete_task(501))
        task = utils._PENDING_DELETE_TASKS[501]
        await self.transition(501)
        await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(task.cancelled())
        self.delete.assert_not_called()
        self.assertTrue(utils.is_temp_vc_id(501))

    async def test_music_timeout_checks_uncached_occupants_and_regrant(self):
        await self.music_room()
        await self.restore_room()
        def add_unknown(_):
            self.guild._update_voice_state(dict(user_id="8"), 501)
            self.guild._members.pop(8)
            self.assertFalse(self.room.members)
            self.assertIn(8, self.room.voice_states)
        with patch("asyncio.sleep", side_effect=add_unknown):
            await self.transition(None, self.music)
            await asyncio.gather(utils._PENDING_DELETE_TASKS[501])
        self.delete.assert_not_called()
        await schedule_delete_if_empty(self.room)
        self.assertFalse(utils.has_delete_task(501))
        self.guild._voice_states.pop(8)
        def regrant(_):
            self.room._fill_overwrites(dict(permission_overwrites=[*self.orig, self.extra]))
        with patch("asyncio.sleep", side_effect=regrant):
            await schedule_delete_if_empty(self.room)
            await asyncio.gather(utils._PENDING_DELETE_TASKS[501])
        self.delete.assert_not_called()

    async def test_no_music_cleanup_for_other_bots_hubs_or_ambiguous_rooms(self):
        await self.music_room()
        await self.restore_room()
        self.guild._update_voice_state(dict(user_id=str(self.music)), None)
        for uid, cid in ((600, 501), (self.music, A.hub_id), (self.music, 501)):
            if cid == 501 and uid == self.music:
                self.room._fill_overwrites(dict(permission_overwrites=[*self.orig, voice_grant(302)]))
            await self.transition(cid, uid)
            await self.transition(None, uid)
            self.assertFalse(utils.has_delete_task(cid))
        self.create.assert_awaited_once()
        self.delete.assert_not_called()

    async def test_each_hub_visit_opens_a_new_room_and_leaves_occupants_in_place(self):
        await self.transition(B.hub_id)
        await self.transition(501)
        self.guild.get_member(8)._roles.add(B.role_id)
        await self.transition(501, uid=8)
        await self.transition(B.hub_id)
        await self.transition(502)
        await self.transition(A.hub_id)
        rooms = [self.guild.get_channel(cid) for cid in (501, 502, 503)]
        self.assertEqual([call.args[0] for call in self.move.await_args_list], rooms)
        self.assertEqual([room_game(r) for r in rooms], [B, B, A])
        self.assertNotEqual(rooms[0].name, rooms[1].name)
        self.assertEqual(rooms[0].members, [self.guild.get_member(8)])
        self.assertFalse(rooms[1].members)
        self.cleanup_room.assert_any_await(rooms[1], force=True)
        self.assertEqual(tempvc_storage.game_bindings(self.guild.id),
                         {501: B.chat_id, 502: B.chat_id, 503: A.chat_id})
        utils.TEMP_VC_IDS.clear()
        utils.TEMP_VC_CHATS.clear()
        await utils.bootstrap_track_temp_vcs(self.guild, name_prefixes=[])
        self.assertEqual([room_game(r) for r in rooms], [B, B, A])

    async def test_duplicate_dispatch_and_same_channel_updates_are_not_new_visits(self):
        event = await self.transition(A.hub_id)
        await self.cog.on_voice_state_update(*event)
        await self.transition(A.hub_id)
        self.create.assert_awaited_once()
        self.move.assert_awaited_once()
        await self.transition(None)
        await self.transition(A.hub_id)
        self.assertEqual(self.move.await_count, 2)
        self.assertEqual(self.move.await_args.args[0].id, 502)

    async def test_batched_gateway_updates_use_the_latest_hub_visit_once(self):
        await self.transition(A.hub_id)

        async def batch(*ids):
            events = [self.guild._update_voice_state(dict(user_id="7"), cid) for cid in ids]
            self.assertIs(events[0][2], events[-1][2])
            await asyncio.gather(*(self.cog.on_voice_state_update(*event) for event in events))

        # The first callback sees hub -> hub even though the user left and returned.
        await batch(501, A.hub_id)
        self.assertEqual([c.args[0].id for c in self.move.await_args_list], [501, 502])
        await self.transition(502)
        # A same-room state update and a subsequent switch share the mutable after.
        await batch(502, 502, B.hub_id)
        self.assertEqual([c.args[0].id for c in self.move.await_args_list], [501, 502, 503])
        self.assertEqual(room_game(self.guild.get_channel(503)), B)
        self.assertEqual(self.create.await_count, 3)

    async def test_leave_and_reenter_during_create_only_moves_latest_visit(self):
        started, finish = asyncio.Event(), asyncio.Event()
        create = self.create.side_effect

        async def delayed(*args, **kwargs):
            started.set()
            await finish.wait()
            return create(*args, **kwargs)

        self.create.side_effect = delayed
        first = asyncio.create_task(self.transition(A.hub_id))
        await asyncio.wait_for(started.wait(), 2)
        await self.transition(None)
        again = asyncio.create_task(self.transition(A.hub_id))
        await asyncio.sleep(0)
        finish.set()
        await asyncio.wait_for(asyncio.gather(first, again), 3)
        self.cleanup_room.assert_awaited_once_with(self.guild.get_channel(501), force=False)
        self.move.assert_awaited_once()
        self.assertEqual(self.move.await_args.args[0].id, 502)

    async def test_create_result_queued_ahead_of_fast_hub_return_cannot_move_twice(self):
        started, finish = asyncio.Event(), asyncio.Event()
        create = self.create.side_effect

        async def delayed(*args, **kwargs):
            started.set()
            await finish.wait()
            return create(*args, **kwargs)

        self.create.side_effect = delayed
        first = asyncio.create_task(self.transition(A.hub_id))
        await asyncio.wait_for(started.wait(), 2)
        # The REST response wakes the creator before the already parsed
        # Gateway transitions can run their async listeners.
        finish.set()
        pending = []
        for cid in (B.hub_id, A.hub_id):
            event = self.guild._update_voice_state(dict(user_id="7"), cid)
            pending.append(asyncio.create_task(self.cog.on_voice_state_update(*event)))
        await asyncio.wait_for(asyncio.gather(first, *pending), 3)
        self.assertEqual([c.args[0].id for c in self.move.await_args_list], [502])
        self.cleanup_room.assert_awaited_once_with(self.guild.get_channel(501), force=False)

    async def test_two_members_enter_together_and_each_get_their_own_room(self):
        self.guild.get_member(8)._roles.add(A.role_id)
        await asyncio.gather(self.transition(A.hub_id), self.transition(A.hub_id, uid=8))
        self.assertEqual(self.create.await_count, 2)
        self.assertEqual(self.move.await_count, 2)
        self.assertEqual({tempvc_storage.creator_id(call.args[0].id)
                          for call in self.move.await_args_list}, {7, 8})

    async def test_plan_creates_without_moving_and_reuses_on_reentry(self):
        attempt = MagicMock()
        i = self.interaction(B)
        room = await self.cog.room_for_plan(i, before_create=attempt)
        self.assertEqual(room_game(room), B)
        self.assertIs(await self.cog.room_for_plan(i, before_create=attempt), room)
        self.create.assert_awaited_once()
        attempt.assert_called_once()
        self.move.assert_not_awaited()
        self.cleanup_room.assert_awaited_once_with(room, force=False)

    async def test_no_admin_bypass_unknown_or_misplaced_channel(self):
        self.assertFalse(user_can_run_tempvc(self.interaction(uid=8)))
        self.assertFalse(user_can_run_tempvc(self.interaction(uid=9)))
        i = self.interaction()
        self.assertTrue(user_can_run_tempvc(i))
        hub = self.guild.get_channel(A.hub_id)
        hub.category_id = A.route_id
        self.assertFalse(user_can_run_tempvc(i))
        hub.name = config.TEMP_VC_HUB_NAME
        await self.join()
        self.create.assert_not_awaited()
        i.channel.category_id = A.route_id
        self.assertTrue(user_can_run_tempvc(i))  # Both still in the original category.
        i.channel.category_id = 11
        hub.category_id = 12
        i.channel = discord.TextChannel(state=self.state, guild=self.guild, data=channel(999, 0, 11))
        self.assertFalse(user_can_run_tempvc(i))

    async def test_current_room_controls_do_not_cross_game_or_role_boundaries(self):
        await self.join()
        room = self.guild.get_channel(501)
        self.user.voice.channel = room
        self.assertIs(self.cog._get_control_channel(self.interaction(), room.id)[1], room)
        self.assertIsNone(self.cog._get_control_channel(self.interaction(B), room.id)[1])
        del self.user._roles[:]
        self.assertIsNone(self.cog._get_control_channel(self.interaction(), room.id)[1])

    async def test_hub_acl_and_spoofed_name_are_not_fallbacks(self):
        hub = self.guild.get_channel(A.hub_id)
        hub.name = config.TEMP_VC_HUB_NAME
        hub._fill_overwrites(dict(permission_overwrites=[
            grant(config.GUILD_ID, view_channel=True, connect=False),
            grant(A.role_id, view_channel=True, connect=True),
        ]))
        self.assertFalse(user_can_run_tempvc(self.interaction()))
        await self.join()
        self.create.assert_not_awaited()
        self.move.assert_not_awaited()

    async def test_individual_hub_deny_is_never_lost(self):
        hub = self.guild.get_channel(A.hub_id)
        self.guild.get_member(8)._roles.append(A.role_id)
        hub._fill_overwrites(dict(permission_overwrites=[
            grant(config.GUILD_ID, view_channel=False, connect=False),
            grant(A.role_id, view_channel=True, connect=True, speak=True),
            dict(grant(8, connect=False, speak=False), type=1)]))
        self.assertFalse(hub.permissions_for(self.guild.get_member(8)).connect)
        await self.join()
        self.create.assert_not_awaited()
        self.move.assert_not_awaited()

    async def test_recheck_after_creation_revocation_blocks_move_and_keeps_cleanup(self):
        def revoke(*args, **kwargs):
            del self.user._roles[:]
            return self.create_payload(*args, **kwargs)
        self.create.side_effect = revoke
        await self.join()
        self.move.assert_not_awaited()
        self.cleanup_room.assert_awaited_once_with(self.guild.get_channel(501), force=False)
        self.assertEqual(tempvc_storage.owned_ids(self.guild.id, 7), [501])

    async def test_recheck_after_ownership_lookup_blocks_plan_and_manual_links(self):
        async def revoke(*args):
            del self.user._roles[:]
            return None
        self.cog._find_owned_room = AsyncMock(side_effect=revoke)
        with self.assertRaises(ValueError):
            await self.cog.room_for_plan(self.interaction())
        self.user._roles.append(A.role_id)
        i = self.interaction()
        await self.cog.menu_entry(i)
        self.assertNotIn("<#", i.edit_original_response.await_args.kwargs["content"])
        self.create.assert_not_awaited()

    async def test_role_replacement_cannot_reassign_a_tracked_room(self):
        await self.join()
        room = self.guild.get_channel(501)
        payload = self.create_payload(*self.create.await_args.args, **self.create.await_args.kwargs)
        room._fill_overwrites({**payload, "permission_overwrites": [
            {**grant, "id": B.role_id} if int(grant["id"]) == A.role_id else grant
            for grant in payload["permission_overwrites"]]})
        self.assertIsNone(room_game(room))
        self.assertEqual(tempvc_storage.game_bindings(self.guild.id), {501: A.chat_id})
        utils.untrack_temp_vc(501)
        self.assertEqual(tempvc_storage.game_bindings(self.guild.id), {})

    async def test_reject_untracked_ambiguous_public_or_changed_room_and_stale_cache(self):
        await self.join()
        self.move.reset_mock()
        payload = self.create_payload(*self.create.await_args.args, **self.create.await_args.kwargs)

        def fetched(**changes):
            return discord.VoiceChannel(guild=self.guild, state=self.state, data={**payload, **changes})

        self.assertEqual(room_game(fetched()), A)
        self.assertIsNone(room_game(fetched(id=502)))
        self.assertIsNone(room_game(fetched(parent_id=12)))
        grants = payload["permission_overwrites"]
        for extra in [grant(B.role_id, connect=True), grant(999, connect=True), dict(grant(8, connect=True), type=1)]:
            self.assertIsNone(room_game(fetched(permission_overwrites=[*grants, extra])))
        self.assertIsNone(room_game(fetched(permission_overwrites=[
            grant(config.GUILD_ID, view_channel=True, connect=True), *grants[1:]])))
        self.guild.get_channel(501).category_id = 12
        self.assertIsNone(room_game(fetched()))
        self.assertFalse(self.cog._can_move_from_hub(
            self.user, A.hub_id, LAYOUT.hub_category_id, self.guild.get_channel(501)))
        self.move.assert_not_awaited()
        self.create.assert_awaited_once()

    def install_profile(self, slug):
        hub_id, (chat_id, role_id, masks) = next(
            (hid, p) for hid, p in PROFILES.items() if GAME_CHATS[p[0]][1] == slug)
        key, _, label = GAME_CHATS[chat_id]
        game = Game(chat_id, hub_id, role_id, label, key)
        self.enterContext(patch('features.central_layout.PRODUCTION', Layout(11, 12, 13, (game,))))
        for rid in masks:
            if self.guild.get_role(rid):
                continue
            if rid == 1417493340819292360:
                self.add_bot_role(rid)
            elif rid == 1362785654492369280:
                self.add_bot_role(rid, bot_id=100, held=False)
            else:
                self.guild._add_role(discord.Role(guild=self.guild, state=self.state,
                                                  data=dict(id=rid, name='same')))
        self.user._roles.append(role_id)
        rows = [dict(id=rid, type=0, allow=a, deny=d) for rid, (a, d) in masks.items()]
        hub = discord.VoiceChannel(state=self.state, guild=self.guild, data=channel(hub_id, 2, 12, rows))
        self.guild._add_channel(hub)
        chat = discord.TextChannel(state=self.state, guild=self.guild, data=channel(
            game.chat_id, 0, 11, [grant(config.GUILD_ID, view_channel=False),
                                  grant(game.role_id, view_channel=True)]))
        self.guild._add_channel(chat)
        return game, hub, chat, rows

    async def test_reviewed_hubs_require_exact_raw_overwrites_and_resolved_roles(self):
        for slug in ('gta', 'fc', '2k', 'apex', 'bf', 'df', 'hd2', 'mh', 'tfd', 'wwm'):
            with self.subTest(slug=slug):
                game, hub, chat, rows = self.install_profile(slug)
                self.assertEqual(entry_game(hub, self.user), game)
                self.assertEqual(entry_game(chat, self.user), game)
                self.assertIsNone(entry_game(hub, self.guild.get_member(9)))
                self.assertFalse(hub.permissions_for(self.guild.get_member(8)).view_channel)
                for i, row in enumerate(rows):
                    for change in (dict(type=1), dict(allow=row['allow'] | 1 << 60),
                                   dict(deny=row['deny'] | 1 << 61)):
                        modified = rows.copy()
                        modified[i] = dict(row, **change)
                        hub._fill_overwrites(dict(permission_overwrites=modified))
                        self.assertIsNone(hub_game(hub))
                for modified in (rows[:-1], rows[:-1] + [rows[0]], rows + [rows[0]],
                                 rows + [grant(302, view_channel=True)],
                                 [grant(config.GUILD_ID, view_channel=False), voice_grant(game.role_id)]):
                    hub._fill_overwrites(dict(permission_overwrites=modified))
                    self.assertIsNone(hub_game(hub))
                hub._fill_overwrites(dict(permission_overwrites=rows[::-1]))
                self.assertEqual(hub_game(hub), game)
                del self.guild._roles[1362785654492369280]
                self.assertIsNone(hub_game(hub))
                self.user._roles.remove(game.role_id)

    async def test_reviewed_hub_never_rebinds_chat_role_or_bot(self):
        game, hub, _, _ = self.install_profile('gta')
        hub.category_id = 13
        self.assertIsNone(hub_game(hub))
        hub.category_id = 12
        for wrong in (Game(A.chat_id, hub.id, game.role_id, 'x', 401),
                      Game(game.chat_id, hub.id, A.role_id, 'x', 401),
                      Game(game.chat_id, A.hub_id, A.role_id, 'x', 401),
                      Game(A.chat_id, A.hub_id, game.role_id, 'x', 401)):
            source = self.guild.get_channel(wrong.hub_id)
            if source is not hub:
                source._fill_overwrites(dict(permission_overwrites=[
                    grant(config.GUILD_ID, view_channel=False), voice_grant(wrong.role_id)]))
            with patch('features.central_layout.PRODUCTION', Layout(11, 12, 13, (wrong,))):
                self.assertIsNone(hub_game(source))
        role = self.guild.get_role(game.role_id)
        for permission in ('administrator', 'manage_channels', 'manage_roles', 'manage_guild'):
            role._permissions = discord.Permissions(**{permission: True}).value
            self.assertIsNone(hub_game(hub))
        role._permissions = 0
        role.managed = True
        self.assertIsNone(hub_game(hub))
        role.managed = False
        self.assertEqual(hub_game(hub), game)
        bot_role = self.guild.get_role(1417493340819292360)
        bot_role.tags.bot_id = 100
        self.assertIsNone(hub_game(hub))
        bot_role.tags.bot_id = self.guild.me.id
        self.assertEqual(hub_game(hub), game)
        self.add_bot_role(303)
        self.assertIsNone(hub_game(hub))
        self.guild.me._roles.remove(1417493340819292360)
        self.assertIsNone(hub_game(hub))
        await self.join(game)
        self.create.assert_not_awaited()

    async def test_inherited_voice_still_requires_effective_access_and_clean_room_grants(self):
        game, hub, chat, _ = self.install_profile('gta')
        default = self.guild.default_role
        for key in ('speak', 'connect'):
            perms = discord.Permissions(view_channel=True, connect=True, speak=True)
            setattr(perms, key, False)
            default._permissions = perms.value
            self.assertEqual(hub_game(hub), game)
            self.assertIsNone(entry_game(chat, self.user))
            await self.join(game)
            self.create.assert_not_awaited()
        default._permissions = discord.Permissions(view_channel=True, connect=True, speak=True).value
        await self.join(game)
        self.move.assert_awaited_once()
        room = self.guild.get_channel(501)
        self.assertEqual(room_game(room), game)
        self.assertEqual(set(room.overwrites), {default, self.guild.get_role(game.role_id), self.guild.me})
        self.assertEqual(room.overwrites[self.guild.get_role(game.role_id)],
                         discord.PermissionOverwrite(view_channel=True, connect=True, speak=True))
        self.assertFalse(room.permissions_for(self.guild.get_member(8)).connect)
        self.assertFalse(room.permissions_for(self.user).manage_channels)

    async def test_real_plan_entry_to_shared_room_and_card_destination(self):
        from cogs.squad_plans import prepare_plan_voice
        from features.game_routing import voice_destination
        from features.squad_notify_confirm import requires_confirmation
        game, _, chat, _ = self.install_profile('fc')
        i = self.interaction(game)
        original_name = chat.category.name
        chat.category.name = '封存'
        self.assertIsNone(entry_game(chat, self.user))
        self.assertIsNone(entry_game(self.guild.get_channel(game.hub_id), self.user))
        chat.category.name = original_name
        routes = {str(game.route_id): game.chat_id}
        cards = NS(state={'settings': {'routes': routes}})
        plan = dict(id='example', owner=7, status='open', start=10, channel=game.chat_id,
                    guild=self.guild.id, game=game.label)
        book = NS(clock=lambda: 20, begin_voice_attempt=MagicMock(),
                  link_voice=MagicMock(return_value={**plan, 'voice': 501}))
        bot = NS(get_cog={'SquadCards': cards, 'TempVC': self.cog}.get)
        cog = NS(book=book, bot=bot, refresh=AsyncMock())
        with (patch('cogs.squad_plans.update_room_panels'),
              patch('cogs.squad_plans.sync_community_rooms', new=AsyncMock(return_value=True))):
            self.assertIn('/501', await prepare_plan_voice(cog, i, plan))
            room = self.guild.get_channel(501)
            self.assertEqual(voice_destination(room, routes), chat.id)
            self.assertTrue(requires_confirmation(room, {}))
            self.assertFalse(room.permissions_for(self.guild.get_member(8)).connect)
            self.move.assert_not_awaited()
            existing = {**plan, 'voice': 501}
            cog.refresh.side_effect = lambda _: self.user._roles.remove(game.role_id)
            with self.assertRaises(ValueError):
                await prepare_plan_voice(cog, i, existing)
            with self.assertRaises(ValueError):
                await prepare_plan_voice(cog, i, existing)
            self.user._roles.append(game.role_id)
            self.guild.get_channel(401).name = 'Apex Legends'
            room.category_id = 401
            from core.squad_modes import category_game
            from features.club_live import room as live_room
            self.assertEqual(category_game(room), '')
            self.assertTrue(requires_confirmation(room, {}))
            with patch.object(discord.VoiceChannel, 'members', [self.user]):
                self.assertIsNone(live_room(cog, room, dict(id='s', destination=chat.id, message=1), False))
            self.assertIsNone(voice_destination(room, routes))
            room.category_id = 13
            routes.clear()
            with self.assertRaises(ValueError):
                await prepare_plan_voice(cog, i, {**plan, 'voice': 501})
            self.assertIsNone(voice_destination(room, routes))
            self.create.assert_awaited_once()
