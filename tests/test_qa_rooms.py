import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import discord

from features import qa_rooms as qa

FIRST, SECOND, *_ = qa.HUBS


def permissions():
    return NS(view_channel=True, connect=True, move_members=True, manage_channels=True, administrator=False)


class Guild:
    def __init__(self):
        self.id = qa.GUILD_ID
        self.default_role = NS(id=self.id, guild=self)
        self.unavailable = False
        self.people = {}
        self.me = self.member(100, bot=True)
        self.me.guild_permissions = discord.Permissions.none()
        self.channels = []
        self.active = self.category(qa.ACTIVE_CATEGORY_ID)
        self.lobby = self.category(qa.HUB_CATEGORY_ID)
        for hub, game in qa.HUBS.items():
            self.voice(hub, f"{game} 開房", self.lobby)
        self.created = []
        self.on_create = lambda room: None

    def member(self, uid, *, bot=False):
        self.people[uid] = NS(id=uid, bot=bot, guild=self, guild_permissions=permissions(),
                              voice=NS(channel=None), move_to=AsyncMock(), hubs=set(qa.HUBS))
        return self.people[uid]

    def get_member(self, uid):
        return self.people.get(uid)

    def get_channel(self, cid):
        return next((ch for ch in self.channels if ch.id == cid), None)

    def channel(self, kind, cid, name):
        ch = Mock(spec=kind)
        ch.id, ch.name, ch.guild = cid, name, self
        grants = {}
        ch.permissions_for.side_effect = lambda m: grants.setdefault(m.id, permissions())
        self.channels.append(ch)
        return ch

    def category(self, cid):
        category = self.channel(discord.CategoryChannel, cid, "Category")
        category.channels = []
        return category

    def voice(self, cid, name, category):
        ch = self.channel(discord.VoiceChannel, cid, name)
        ch.members, ch.voice_states, ch.user_limit = [], {}, 0
        ch.category_id = category.id
        category.channels.append(ch)
        return ch

    async def create_voice_channel(self, name, *, category, overwrites, reason):
        await asyncio.sleep(0)
        room = self.voice(99000 + len(self.created), name, category)
        room.overwrites = overwrites
        self.created.append(room)
        self.on_create(room)
        return room


class QARoomTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Isolate room lifecycles from real SDK game-role checks in qa_guard.
        self.overwrites = {hub: {Mock(spec=discord.Role): discord.PermissionOverwrite(connect=True)}
                           for hub in qa.HUBS}
        self.enterContext(patch.object(qa.qa_guard, "can_open", side_effect=lambda g, m, h: bool(
            m and m.guild is g and not m.bot and g.get_member(m.id) is m and h in m.hubs)))
        self.enterContext(patch.object(qa.qa_guard, "room_overwrites",
                                       side_effect=lambda g, h: self.overwrites.get(h)))
        self.enterContext(patch.object(qa.qa_guard, "secure_room", side_effect=lambda ch, h:
                                       bool(ch.overwrites) and ch.overwrites == self.overwrites.get(h)))
        self.path = Path(tmp.name)
        self.guild = Guild()
        self.owner = self.guild.member(1)
        self.other = self.guild.member(2)
        self.hub = self.guild.get_channel(FIRST)
        self.rooms = qa.QARooms(self.path)
        self.addAsyncCleanup(self.rooms.close)
        await self.rooms.ready(self.guild)

    async def restart(self):
        await self.rooms.close()
        self.rooms = qa.QARooms(self.path)
        self.addAsyncCleanup(self.rooms.close)
        await self.rooms.ready(self.guild)

    async def drain_cleanup(self):
        # With EMPTY_SECONDS patched to zero, wait for the actual cleanup
        # including serialized ledger writes, not a machine-dependent delay.
        pending = tuple(self.rooms._timers.values())
        if pending:
            await asyncio.wait_for(asyncio.gather(*pending), timeout=5)
        else:
            await asyncio.sleep(0)

    async def enter(self, member=None, hub=None):
        member = member or self.owner
        hub = hub or self.hub
        member.voice.channel = hub
        await self.rooms.voice_update(member, NS(channel=None), NS(channel=hub))

    async def chat(self, hub=FIRST, authorized=lambda: True, *, fresh=False):
        return await self.rooms.open_from_chat(self.owner, hub, authorized, fresh=fresh)

    async def presence(self, member, room, *, joined):
        if joined:
            room.members.append(member)
            room.voice_states[member.id] = member.voice
        else:
            room.members.remove(member)
            del room.voice_states[member.id]
        before = member.voice.channel
        member.voice.channel = room if joined else None
        await self.rooms.voice_update(member, NS(channel=before), member.voice)

    async def test_chat_without_voice_reuses_receipt_without_moving_or_extending_idle(self):
        self.owner.voice = None
        for category in (self.guild.active, self.guild.lobby):
            category.permissions_for(self.owner).connect = False
        room = await self.chat()
        self.assertIs(room, self.guild.created[0])
        self.assertEqual(room.overwrites, self.overwrites[FIRST])
        self.assertEqual(room.name, f"{qa.HUBS[FIRST]}｜小隊 1")
        timer = self.rooms._timers[room.id]
        self.assertIs(await self.chat(), room)
        self.assertIs(self.rooms._timers[room.id], timer)
        self.assertIsNone(await self.chat(SECOND))
        await self.restart()
        self.owner.voice = NS(channel=self.guild.get_channel(SECOND))
        self.assertIs(await self.chat(), room)
        self.assertIsNone(await self.chat(authorized=lambda: False))
        self.guild.channels.remove(room)
        self.assertIsNone(await self.chat())
        self.owner.move_to.assert_not_awaited()
        self.assertEqual(len(self.guild.created), 1)

    async def test_fresh_is_exclusive_across_concurrent_calls_and_restart(self):
        self.assertFalse(self.rooms.reserved(self.guild, self.owner.id))
        results = await asyncio.gather(self.chat(fresh=True), self.chat(fresh=True))
        room, = self.guild.created
        self.assertCountEqual(results, [room, None])
        self.assertIs(await self.chat(), room)
        await self.restart()
        timer = self.rooms._timers[room.id]
        self.assertIsNone(await self.chat(fresh=True))
        self.assertIsNone(await self.chat(SECOND, fresh=True))
        self.assertIs(self.rooms._timers[room.id], timer)
        self.assertTrue(self.rooms.reserved(self.guild, self.owner.id))
        self.assertIs(self.rooms.owned(self.guild, self.owner.id, FIRST), room)
        self.assertEqual(self.guild.created, [room])
        self.owner.move_to.assert_not_awaited()

    async def test_owned_checks_live_receipt_and_room_not_membership_or_capacity(self):
        room = await self.chat(fresh=True)
        self.assertIsNone(self.rooms.owned(self.guild, self.other.id, FIRST))
        self.assertIsNone(self.rooms.owned(self.guild, self.owner.id, SECOND))
        self.assertIsNone(self.rooms.owned(Guild(), self.owner.id, FIRST))
        self.assertTrue(self.rooms.reserved(Guild(), self.other.id))
        await self.presence(self.other, room, joined=True)
        room.user_limit = 1
        self.owner.hubs.clear()
        self.assertIs(self.rooms.owned(self.guild, self.owner.id, FIRST), room)
        for obj, key, value in (
            (room, "overwrites", self.overwrites[SECOND]),
            (room, "category_id", qa.HUB_CATEGORY_ID),
            (room, "name", "repurposed"),
            (room.permissions_for(self.guild.me), "manage_channels", False),
        ):
            with patch.object(obj, key, value):
                self.assertIsNone(self.rooms.owned(self.guild, self.owner.id, FIRST))
                self.assertTrue(self.rooms.reserved(self.guild, self.owner.id))
        self.rooms.pause()
        self.assertIsNone(self.rooms.owned(self.guild, self.owner.id, FIRST))
        self.assertTrue(self.rooms.reserved(self.guild, self.other.id))
        self.assertTrue(await self.rooms.ready(self.guild))
        self.assertFalse(self.rooms.reserved(self.guild, self.other.id))
        self.assertIs(self.rooms.owned(self.guild, self.owner.id, FIRST), room)
        self.guild.channels.remove(room)
        self.assertIsNone(self.rooms.owned(self.guild, self.owner.id, FIRST))
        self.assertTrue(self.rooms.reserved(self.guild, self.owner.id))

    async def test_cleanup_withholds_room_until_delete_confirmed(self):
        async def deleting(**kwargs):
            self.assertTrue(self.rooms.reserved(self.guild, self.owner.id))
            self.assertIsNone(self.rooms.owned(self.guild, self.owner.id, FIRST))

        with patch.object(qa, "EMPTY_SECONDS", 0):
            room = await self.chat(fresh=True)
            room.delete.side_effect = deleting
            await self.drain_cleanup()
        room.delete.assert_awaited_once()
        self.assertFalse(self.rooms.reserved(self.guild, self.owner.id))
        self.assertIsNone(self.rooms.owned(self.guild, self.owner.id, FIRST))
        self.assertIs(await self.chat(fresh=True), self.guild.created[1])

    async def test_uncertain_delete_cannot_be_reused_by_fresh(self):
        with patch.object(qa, "EMPTY_SECONDS", 0), self.assertLogs(qa.log, level="WARNING"):
            room = await self.chat(fresh=True)
            room.delete.side_effect = TimeoutError
            await self.drain_cleanup()
        self.assertIsNone(self.rooms.owned(self.guild, self.owner.id, FIRST))
        self.assertTrue(self.rooms.reserved(self.guild, self.owner.id))
        self.assertIsNone(await self.chat(fresh=True))
        self.assertEqual(self.guild.created, [room])

    async def test_chat_and_voice_serialize_one_creation_and_only_voice_moves(self):
        for category in (self.guild.active, self.guild.lobby):
            category.permissions_for(self.owner).connect = False
        first, _, second = await asyncio.gather(self.chat(), self.enter(), self.chat())
        room, = self.guild.created
        self.assertIs(first, room)
        self.assertIs(second, room)
        self.owner.move_to.assert_awaited_once()
        self.assertIs(self.owner.move_to.await_args.args[0], room)

    async def test_invalid_chat_or_missing_overwrites_never_reserve(self):
        self.assertIsNone(await self.chat(9999))
        self.assertIsNone(await self.chat(authorized=None))
        self.assertIsNone(await self.chat(authorized=lambda: False))
        self.assertIsNone(await self.rooms.open_from_chat(Guild().member(1), FIRST, lambda: True))
        self.assertIsNone(await self.rooms.open_from_chat(self.guild.me, FIRST, lambda: True))
        self.owner.hubs.remove(FIRST)
        self.assertIsNone(await self.chat())
        await self.enter()
        self.owner.hubs.add(FIRST)
        del self.overwrites[FIRST]
        self.assertIsNone(await self.chat())
        await self.enter()
        self.assertEqual(self.guild.created, [])
        self.assertEqual(list(self.path.iterdir()), [])

    async def test_chat_source_revoked_after_creation_still_cleans_exact_empty_room(self):
        allowed = Mock(return_value=True)
        self.guild.on_create = lambda ch: setattr(allowed, "return_value", False)
        with patch.object(qa, "EMPTY_SECONDS", 0):
            self.assertIsNone(await self.chat(authorized=allowed))
            await self.drain_cleanup()
        room, = self.guild.created
        room.delete.assert_awaited_once()
        self.owner.move_to.assert_not_awaited()
        self.assertEqual(self.rooms._rooms, {})

    async def test_changed_game_grants_after_reservation_abort_before_creation(self):
        with patch.object(qa.qa_guard, "room_overwrites",
                          side_effect=[self.overwrites[FIRST], self.overwrites[SECOND]]):
            self.assertIsNone(await self.chat())
        self.assertEqual(self.guild.created, [])
        await self.restart()
        self.assertIsNotNone(await self.chat())

    async def test_recheck_game_and_room_access_for_both_paths_and_listing(self):
        room = await self.chat()
        await self.presence(self.other, room, joined=True)
        self.assertEqual(self.rooms.active(self.guild, self.owner), [room])
        for obj, field, value in (
            (self.owner, "hubs", {SECOND}),
            (room, "overwrites", self.overwrites[SECOND]),
            (room, "user_limit", 1),
            (room.permissions_for(self.owner), "connect", False),
        ):
            with patch.object(obj, field, value):
                self.assertIsNone(await self.chat())
                await self.enter()
                self.assertEqual(self.rooms.active(self.guild, self.owner), [])
        self.owner.move_to.assert_not_awaited()
        self.assertEqual(len(self.guild.created), 1)

    async def test_mismatched_new_room_is_never_returned_or_entered_but_cleaned(self):
        self.guild.on_create = lambda ch: setattr(ch, "overwrites", self.overwrites[SECOND])
        with patch.object(qa, "EMPTY_SECONDS", 0):
            self.assertIsNone(await self.chat())
            await self.enter(self.other)
            await self.drain_cleanup()
        self.owner.move_to.assert_not_awaited()
        self.other.move_to.assert_not_awaited()
        self.assertEqual(len(self.guild.created), 2)
        for room in self.guild.created:
            room.delete.assert_awaited_once()

    async def test_chat_source_change_before_post_headers_prevents_write_and_duplicate(self):
        allowed = Mock(return_value=True)
        trace = qa.qa_guard.qa_trace()
        trace.freeze()
        params = NS(method="POST", url=NS(path=f"/guilds/{qa.GUILD_ID}/channels"))
        create = self.guild.create_voice_channel

        async def delayed(*args, **kwargs):
            await trace.on_request_start.send(None, None, params)
            allowed.return_value = False
            await trace.on_request_headers_sent.send(None, None, params)
            return await create(*args, **kwargs)

        self.guild.create_voice_channel = AsyncMock(side_effect=delayed)
        with self.assertLogs(qa.log, level="WARNING"):
            self.assertIsNone(await self.chat(authorized=allowed))
        await self.restart()
        await self.enter()
        self.guild.create_voice_channel.assert_awaited_once()
        self.assertEqual(self.guild.created, [])

    async def test_revoked_room_before_patch_headers_stops_voice_move(self):
        room = await self.chat()
        trace = qa.qa_guard.qa_trace()
        trace.freeze()
        params = NS(method="PATCH", url=NS(path=f"/guilds/{qa.GUILD_ID}/members/{self.owner.id}"))

        async def delayed(*args, **kwargs):
            await trace.on_request_start.send(None, None, params)
            room.overwrites = self.overwrites[SECOND]
            await trace.on_request_headers_sent.send(None, None, params)
            self.fail("A changed room must not receive a voice move")

        self.owner.move_to.side_effect = delayed
        with self.assertLogs(qa.log, level="WARNING"):
            await self.enter()
        self.owner.move_to.assert_awaited_once()
        self.assertIsNone(await self.chat())

    async def test_concurrent_joins_skip_samples_and_other_existing_names(self):
        name = qa.HUBS[FIRST]
        sample = self.guild.voice(next(iter(qa.SAMPLE_IDS)), f"{name}｜小隊 1", self.guild.active)
        unrelated = self.guild.voice(7500, f"{name}｜小隊 2", self.guild.active)
        await asyncio.gather(self.enter(), self.enter(), self.enter(self.other))
        self.assertEqual([ch.name for ch in self.guild.created], [f"{name}｜小隊 3", f"{name}｜小隊 4"])
        self.owner.move_to.assert_awaited_once()
        self.other.move_to.assert_awaited_once()
        self.assertIs(self.owner.move_to.await_args.args[0], self.guild.created[0])
        self.assertIs(self.other.move_to.await_args.args[0], self.guild.created[1])
        self.assertEqual(self.rooms.active(self.guild, self.owner), [])
        with patch.object(qa, "EMPTY_SECONDS", 0):
            await self.restart()
            self.assertEqual(len(self.rooms._timers), 2)
            await self.drain_cleanup()
        sample.delete.assert_not_awaited()
        unrelated.delete.assert_not_awaited()
        for room in self.guild.created:
            room.delete.assert_awaited_once()

    async def test_reuse_on_same_hub_only_after_restart_no_duplicate_on_cache_miss(self):
        await self.enter()
        room, = self.guild.created
        await self.restart()
        await self.enter(hub=self.guild.get_channel(SECOND))
        self.owner.move_to.assert_awaited_once()
        await self.enter()
        self.assertEqual(self.owner.move_to.await_count, 2)
        self.assertIs(self.owner.move_to.await_args.args[0], room)
        self.guild.channels.remove(room)
        await self.enter()
        self.assertEqual(self.owner.move_to.await_count, 2)
        self.assertEqual(len(self.guild.created), 1)

    async def test_wrong_scope_admin_and_lost_permissions_are_inert(self):
        other = Guild()
        other.id += 1
        await self.rooms.ready(other)
        await self.enter(other.member(5), other.get_channel(FIRST))
        self.assertEqual(other.created, [])
        await self.enter(self.guild.me)
        await self.enter(hub=self.guild.voice(8001, self.hub.name, self.guild.lobby))
        for obj, key, value in (
            (self.guild.me, "guild_permissions", discord.Permissions(administrator=True)),
            (self.guild, "unavailable", True),
            (self.hub, "category_id", qa.ACTIVE_CATEGORY_ID),
            (self.hub, "name", "wrong"),
            (self.hub.permissions_for(self.owner), "connect", False),
            (self.hub.permissions_for(self.guild.me), "move_members", False),
            (self.guild.active.permissions_for(self.guild.me), "manage_channels", False),
            (self.hub.permissions_for(self.owner), "view_channel", False),
        ):
            with patch.object(obj, key, value):
                await self.enter()
        self.assertEqual(self.guild.created, [])
        self.assertEqual(list(self.path.iterdir()), [])

    async def test_reevaluate_after_create_and_before_reuse(self):
        self.guild.on_create = lambda ch: setattr(self.owner.voice, "channel", self.guild.get_channel(SECOND))
        await self.enter()
        room, = self.guild.created
        for obj, key, value in (
            (room, "category_id", qa.HUB_CATEGORY_ID),
            (room, "name", "wrong"),
            (room.permissions_for(self.owner), "view_channel", False),
            (room.permissions_for(self.guild.me), "move_members", False),
        ):
            with patch.object(obj, key, value):
                await self.enter()
        room.user_limit = 1
        room.voice_states[98] = NS()
        await self.enter()
        self.owner.move_to.assert_not_awaited()
        self.assertEqual(len(self.guild.created), 1)

    async def test_member_and_bot_revocation_during_creation(self):
        self.guild.on_create = lambda ch: setattr(self.hub.permissions_for(self.owner), "connect", False)
        await self.enter()
        self.guild.on_create = lambda ch: setattr(self.guild.me, "guild_permissions", discord.Permissions(administrator=True))
        await self.enter(self.other)
        self.assertEqual(len(self.guild.created), 2)
        self.owner.move_to.assert_not_awaited()
        self.other.move_to.assert_not_awaited()

    async def test_occupied_visible_managed_rooms_only(self):
        await self.enter()
        room, = self.guild.created
        await self.presence(self.owner, room, joined=True)
        unrelated = self.guild.voice(7501, room.name, self.guild.active)
        unrelated.members.append(self.other)
        await self.restart()
        self.assertEqual(self.rooms.active(self.guild, self.other), [room])
        with patch.object(room, "user_limit", 1):
            self.assertEqual(self.rooms.active(self.guild, self.other), [])
            self.assertEqual(self.rooms.active(self.guild, self.owner), [room])
        with patch.object(room.permissions_for(self.other), "connect", False):
            self.assertEqual(self.rooms.active(self.guild, self.other), [])
        with patch.object(self.guild.me, "guild_permissions", discord.Permissions(administrator=True)):
            self.assertEqual(self.rooms.active(self.guild, self.other), [])
        with patch.object(room, "members", [self.guild.me]):
            self.assertEqual(self.rooms.active(self.guild, self.other), [])
        self.assertEqual(self.rooms.active(self.guild, Guild().member(2)), [])

    async def test_countdown_cancelled_and_rechecked_even_with_incomplete_member_cache(self):
        await self.enter()
        room, = self.guild.created
        await self.presence(self.owner, room, joined=True)
        with patch.object(qa, "EMPTY_SECONDS", 0):
            await self.presence(self.owner, room, joined=False)
            await self.presence(self.other, room, joined=True)
            await self.drain_cleanup()
            room.delete.assert_not_awaited()
            await self.presence(self.other, room, joined=False)
            room.voice_states[42] = NS()
            await self.drain_cleanup()
            room.delete.assert_not_awaited()
            room.voice_states.clear()
            await self.restart()
            await self.drain_cleanup()
            room.delete.assert_awaited_once()
            await self.restart()
            await self.drain_cleanup()
            room.delete.assert_awaited_once()

    async def test_cleanup_rechecks_identity_and_permissions(self):
        await self.enter()
        room, = self.guild.created
        with patch.object(qa, "EMPTY_SECONDS", 0):
            for obj, key, value in (
                (room, "name", "repurposed"),
                (room, "category_id", qa.HUB_CATEGORY_ID),
                (room.permissions_for(self.guild.me), "manage_channels", False),
                (self.guild.active.permissions_for(self.guild.me), "manage_channels", False),
                (self.guild, "unavailable", True),
                (self.guild.me, "guild_permissions", discord.Permissions(administrator=True)),
            ):
                await self.rooms.ready(self.guild)
                with patch.object(obj, key, value):
                    await self.drain_cleanup()
                room.delete.assert_not_awaited()

    async def test_pause_during_create_preserves_receipt_without_move_or_deletion(self):
        self.guild.on_create = lambda ch: self.rooms.pause()
        with patch.object(qa, "EMPTY_SECONDS", 0):
            await asyncio.gather(self.enter(), self.enter(self.other))
            room, = self.guild.created
            await self.enter()
            await self.drain_cleanup()
            self.owner.move_to.assert_not_awaited()
            room.delete.assert_not_awaited()
            await self.rooms.ready(self.guild)
            await self.enter()
            self.assertIs(self.owner.move_to.await_args.args[0], room)
            self.rooms.pause()
            await self.drain_cleanup()
            room.delete.assert_not_awaited()

    async def test_invalid_receipt_or_foreign_ledger_fail_closed(self):
        await self.enter()
        room, = self.guild.created
        ledger = self.path / "qa_rooms.json"
        data = json.loads(ledger.read_text())
        sample = self.guild.voice(next(iter(qa.SAMPLE_IDS)), room.name, self.guild.active)
        for bad in ({"guild": 999}, {"bot": 999}, {"rooms": [dict(data["rooms"][0], channel=sample.id)]}):
            ledger.write_text(json.dumps({**data, **bad}))
            with self.assertLogs(qa.log, level="ERROR"):
                await self.restart()
            await self.enter(self.other)
        self.assertEqual(len(self.guild.created), 1)
        sample.delete.assert_not_awaited()

    async def test_inconclusive_creation_does_not_duplicate_after_restart(self):
        self.guild.create_voice_channel = AsyncMock(side_effect=TimeoutError)
        with self.assertLogs(qa.log, level="WARNING"):
            await self.enter()
        await self.restart()
        self.assertIsNone(self.rooms.owned(self.guild, self.owner.id, FIRST))
        self.assertTrue(self.rooms.reserved(self.guild, self.owner.id))
        self.assertIsNone(await self.chat(fresh=True))
        await self.enter()
        self.guild.create_voice_channel.assert_awaited_once()
        self.owner.move_to.assert_not_awaited()

    async def test_every_fixed_hub_moves_only_to_the_active_category(self):
        self.assertEqual(len(qa.HUBS), 11)
        for uid, (hub, game) in enumerate(qa.HUBS.items(), 10):
            member = self.guild.member(uid)
            await self.enter(member, self.guild.get_channel(hub))
            member.move_to.assert_awaited_once()
            target = member.move_to.await_args.args[0]
            self.assertEqual(target.category_id, qa.ACTIVE_CATEGORY_ID)
            self.assertEqual(target.name, f"{game}｜小隊 1")

    async def test_stale_ready_waiting_on_old_create_cannot_revive_after_disconnect(self):
        started, release = asyncio.Event(), asyncio.Event()
        create = self.guild.create_voice_channel

        async def delayed(*args, **kwargs):
            started.set()
            await release.wait()
            return await create(*args, **kwargs)

        self.guild.create_voice_channel = delayed
        opening = asyncio.create_task(self.enter())
        await asyncio.wait_for(started.wait(), timeout=1)
        old_ready = asyncio.create_task(self.rooms.ready(self.guild))
        await asyncio.sleep(0)
        self.rooms.pause()
        release.set()
        await asyncio.gather(opening, old_ready)
        await self.enter(self.other)
        self.owner.move_to.assert_not_awaited()
        self.other.move_to.assert_not_awaited()
        self.assertEqual(len(self.guild.created), 1)
        await self.rooms.close()
        await self.rooms.ready(self.guild)
        await self.enter()
        self.owner.move_to.assert_not_awaited()

    async def test_failed_reservation_write_prevents_external_change(self):
        with patch.object(qa.os, "replace", side_effect=OSError), self.assertLogs(qa.log, level="ERROR"):
            await self.enter()
        self.assertEqual(list(self.path.iterdir()), [])
        await self.enter()
        self.assertEqual(self.guild.created, [])

    async def test_failed_move_still_cleans_only_the_empty_created_room(self):
        self.owner.move_to.side_effect = TimeoutError
        with patch.object(qa, "EMPTY_SECONDS", 0), self.assertLogs(qa.log, level="WARNING"):
            await self.enter()
            room, = self.guild.created
            room.delete.assert_not_awaited()
            await self.drain_cleanup()
        room.delete.assert_awaited_once()
