"""Exercise the existing voice listener and slash command with a non-game member."""
import asyncio
import hashlib
import json
import time
import unittest
from copy import copy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import test_central_voice as sdk

import config
import utils
from cogs import tempvc
from cogs.squad_plans import PlanForm, prepare_plan_voice, squad_channel
from features.plan_inspiration import lobby
from features import lounge_voice, tempvc_storage
from features.plan_delivery import PlanDelivery, same_audience
from features.game_routing import voice_destination


PUBLIC, HUB = 81, 82
REAL_CLEANUP = tempvc.schedule_delete_if_empty


def profile(*channels):
    rows = [sorted((o.type, o.id, o.allow, o.deny) for o in c._overwrites) for c in channels]
    digest = hashlib.sha256(json.dumps(rows, separators=(',', ':')).encode()).hexdigest()
    return json.dumps([PUBLIC, HUB, digest])


class LoungeTests(unittest.IsolatedAsyncioTestCase):
    transition = sdk.CentralVoiceTests.transition

    def setUp(self):
        # Load real permission dependencies before the SDK fixture patches verification.
        from features import squad_reunion  # noqa: F401
        sdk.CentralVoiceTests.setUp(self)
        self.user = self.guild.get_member(8)  # no game roles
        self.cog.bot.get_channel.side_effect = self.guild.get_channel
        self.cog.bot.get_cog.return_value = None
        self.guild.default_role._permissions |= discord.Permissions(send_messages=True, read_message_history=True).value
        self.category = self.add(PUBLIC, 4)
        self.chat = self.add(config.PUBLIC_CHAT_CHANNEL_ID, 0, PUBLIC)
        self.hub = self.add(HUB, 2, sdk.LAYOUT.hub_category_id, [sdk.grant(self.guild.id, stream=False)])
        self.hub.name = '閒聊開房'
        self.enterContext(patch.object(config, 'PUBLIC_VOICE_LAYOUT', profile(self.category, self.hub), create=True))
        self.state.http.get_all_guild_channels = AsyncMock(return_value=[])
        self.state.http.bulk_channel_update = AsyncMock()

    def add(self, cid, kind, parent=None, grants=()):
        cls = {0: discord.TextChannel, 2: discord.VoiceChannel, 4: discord.CategoryChannel}[kind]
        c = cls(guild=self.guild, state=self.state, data=sdk.channel(cid, kind, parent, grants))
        self.guild._add_channel(c)
        return c

    def create_payload(self, *args, **kwargs):
        kwargs.setdefault('permission_overwrites', [])
        return sdk.CentralVoiceTests.create_payload(self, *args, **kwargs)

    def click(self, channel=None, uid=8):
        i = sdk.CentralVoiceTests.interaction(self, uid=uid)
        i.channel = channel or self.chat
        i.channel_id = i.channel.id
        i.response.is_done = lambda: False
        i.response.send_message = AsyncMock()
        return i

    def centralize(self):
        self.chat.category_id = sdk.LAYOUT.chat_category_id
        self.chat.name = '綜合閒聊'

    async def music_lounge(self, *, original=()):
        self.centralize()
        self.music = 411916947773587456
        data = sdk.member(self.music, [])
        data["user"]["bot"] = True
        self.guild._add_member(discord.Member(data=data, guild=self.guild, state=self.state))
        self.category._fill_overwrites(dict(permission_overwrites=list(original)))
        config.PUBLIC_VOICE_LAYOUT = profile(self.category, self.hub)
        await self.transition(HUB, 8)
        room = self.guild.get_channel(501)
        self.assertIs(self.move.await_args.args[0], room)
        self.assertEqual(room.name, '閒聊 • 1')
        self.assertIsNone(sdk.room_game(room))
        self.assertTrue(lounge_voice.binding(self.guild).room_matches(room))
        await self.transition(room.id, 8)
        self.enterContext(patch.object(tempvc, 'schedule_delete_if_empty', REAL_CLEANUP))
        self.enterContext(patch.object(utils, '_PENDING_DELETE_TASKS', {}))
        self.addCleanup(utils.cancel_all_delete_tasks)
        self.delete = self.state.http.delete_channel = AsyncMock()
        self.clock = self.enterContext(patch.object(tempvc, 'time', wraps=time))
        self.clock.monotonic.return_value = 100
        return room

    async def change_grants(self, room, grants):
        before = copy(room)
        room._fill_overwrites(dict(permission_overwrites=grants))
        await self.cog.on_guild_channel_update(before, room)

    async def test_lounge_music_existing_access_survives_without_override(self):
        original = dict(sdk.grant(411916947773587456, connect=True, speak=True), type=1)
        room = await self.music_lounge(original=[original])
        self.assertTrue(room.permissions_for(self.guild.get_member(self.music)).connect)
        await self.transition(room.id, self.music)
        await self.transition(None, 8)
        self.assertFalse(utils.has_delete_task(room.id))
        self.clock.monotonic.return_value += 42
        with patch('asyncio.sleep', new_callable=AsyncMock) as wait:
            await self.transition(None, self.music)
            await asyncio.gather(utils._PENDING_DELETE_TASKS[room.id])
            wait.assert_awaited_once_with(78)
        self.delete.assert_awaited_once_with(room.id, reason='Temp VC idle timeout')
        self.assertEqual(room.overwrites, self.category.overwrites)

    async def test_lounge_music_waits_for_exact_restore_and_keeps_private_controls(self):
        deny = sdk.grant(self.guild.id, stream=False)
        room = await self.music_lounge(original=[deny])
        grant = dict(sdk.grant(self.music, connect=True, send_messages=True, embed_links=True), type=1)
        await self.change_grants(room, [deny, grant])
        self.assertFalse(lounge_voice.binding(self.guild).room_matches(room))
        await self.transition(room.id, self.music)
        await self.transition(None, self.music)
        await self.transition(None, 8)
        self.assertFalse(utils.has_delete_task(room.id))
        await self.change_grants(room, [dict(grant, allow=0, deny=discord.Permissions.connect.flag), deny])
        await self.cog._schedule_cleanup(room, force=True)
        self.assertFalse(utils.has_delete_task(room.id))
        self.clock.monotonic.return_value += 30
        await self.change_grants(room, [deny])
        self.assertTrue(utils.has_delete_task(room.id))
        await self.transition(room.id, 8)
        self.assertFalse(utils.has_delete_task(room.id))
        self.assertEqual(self.cog._get_control_channel(self.click(room), room.id), (self.user, room, None))
        self.delete.assert_not_called()

    async def test_lounge_music_cold_sweep_rechecks_discord_after_restart(self):
        room = await self.music_lounge()
        await self.transition(room.id, self.music)
        await self.transition(None, 8)
        await self.change_grants(room, [dict(sdk.grant(7, connect=False), type=1)])
        await self.transition(None, self.music)
        utils.TEMP_VC_IDS.clear()
        utils.TEMP_VC_CHATS.clear()
        await utils.bootstrap_track_temp_vcs(self.guild, name_prefixes=[])
        self.assertEqual(utils.TEMP_VC_CHATS[room.id], self.chat.id)
        restarted = tempvc.TempVC(self.cog.bot)
        await restarted._schedule_cleanup(room, force=True)
        self.assertFalse(utils.has_delete_task(room.id))
        room._fill_overwrites(dict(permission_overwrites=[]))
        def drift(_):
            room._fill_overwrites(dict(permission_overwrites=[sdk.grant(302, connect=True)]))
        with patch('asyncio.sleep', side_effect=drift):
            await restarted._schedule_cleanup(room, force=True)
            await asyncio.gather(utils._PENDING_DELETE_TASKS[room.id])
        self.delete.assert_not_called()

    async def test_cold_lounge_timer_cannot_delete_across_gateway_gap(self):
        room = await self.music_lounge()
        await self.transition(room.id, self.music)
        await self.transition(None, 8)
        await self.transition(None, self.music)
        await self.cog.cog_unload()
        self.cog.bot.guilds = [self.guild]
        self.cog.bot.get_guild.return_value = self.guild
        restarted = tempvc.TempVC(self.cog.bot)
        async def lose_gateway(_):
            await restarted.on_disconnect()
        with (patch.object(tempvc, 'get_sweep_interval_seconds', return_value=0),
              patch('asyncio.sleep', side_effect=lose_gateway)):
            await restarted.on_ready()
            await asyncio.gather(utils._PENDING_DELETE_TASKS[room.id])
        self.delete.assert_not_called()
        await restarted._recover_cleanup(room)
        self.assertFalse(utils.has_delete_task(room.id))
        with patch('asyncio.sleep', new_callable=AsyncMock) as wait:
            await restarted.on_resumed()
            await asyncio.gather(utils._PENDING_DELETE_TASKS[room.id])
            wait.assert_awaited_once_with(120)
        self.delete.assert_awaited_once_with(room.id, reason='Temp VC idle timeout')

    async def test_cold_lounge_timer_cannot_switch_to_game(self):
        room = await self.music_lounge()
        self.guild._update_voice_state(dict(user_id="8"), None)
        def rebind(_):
            utils.TEMP_VC_CHATS[room.id] = sdk.A.chat_id
        with patch('asyncio.sleep', side_effect=rebind):
            await self.cog._schedule_cleanup(room, force=True)
            await asyncio.gather(utils._PENDING_DELETE_TASKS[room.id])
        self.delete.assert_not_called()

    async def test_lounge_music_timer_rechecks_original_template(self):
        room = await self.music_lounge()
        await self.transition(room.id, self.music)
        await self.transition(None, 8)
        def drift(_):
            self.category._fill_overwrites(dict(permission_overwrites=[sdk.grant(self.guild.id, stream=False)]))
        with patch('asyncio.sleep', side_effect=drift):
            await self.transition(None, self.music)
            await asyncio.gather(utils._PENDING_DELETE_TASKS[room.id])
        self.delete.assert_not_called()
        self.assertTrue(utils.is_temp_vc_id(room.id))

    async def test_lounge_music_restore_before_departure_and_reconnect(self):
        room = await self.music_lounge()
        grant = dict(sdk.grant(self.music, connect=True), type=1)
        await self.change_grants(room, [grant])
        await self.transition(room.id, self.music)
        await self.transition(None, 8)
        await self.change_grants(room, [])
        self.assertIn(self.music, room.voice_states)
        self.assertFalse(utils.has_delete_task(room.id))
        self.clock.monotonic.return_value += 85
        await self.cog.on_disconnect()
        await self.transition(None, self.music)
        self.assertFalse(utils.has_delete_task(room.id))
        self.cog.bot.get_guild.return_value = self.guild
        with patch('asyncio.sleep', new_callable=AsyncMock) as wait:
            await self.cog.on_resumed()
            await asyncio.gather(utils._PENDING_DELETE_TASKS[room.id])
            wait.assert_awaited_once_with(120)
        self.delete.assert_awaited_once_with(room.id, reason='Temp VC idle timeout')

    async def test_lounge_music_timer_rejects_rebinding_and_unrelated_member_edits(self):
        room = await self.music_lounge()
        await self.transition(room.id, self.music)
        await self.transition(None, self.music)
        self.assertNotIn(HUB, self.cog._music_rooms)
        self.assertFalse(utils.has_delete_task(room.id))
        await self.change_grants(room, [dict(sdk.grant(7, connect=False), type=1)])
        await self.transition(None, 8)
        await self.cog._schedule_cleanup(room, force=True)
        self.assertFalse(utils.has_delete_task(room.id))
        def rebind(_):
            utils.TEMP_VC_CHATS[room.id] = sdk.A.chat_id
        with patch('asyncio.sleep', side_effect=rebind):
            await self.change_grants(room, [])
            await asyncio.gather(utils._PENDING_DELETE_TASKS[room.id])
        self.delete.assert_not_called()
        self.assertTrue(utils.is_temp_vc_id(room.id))

    async def test_central_lounge_non_gamer_restart_and_room_controls(self):
        self.centralize()
        self.category._fill_overwrites(dict(permission_overwrites=[
            sdk.grant(self.guild.id, stream=False), sdk.grant(302, connect=False)]))
        config.PUBLIC_VOICE_LAYOUT = profile(self.category, self.hub)
        await self.transition(HUB, 8)
        room = self.guild.get_channel(501)
        self.assertEqual(room.category_id, sdk.LAYOUT.active_category_id)
        self.assertEqual(room.name, '閒聊 • 1')
        self.assertEqual(room.overwrites, self.category.overwrites)
        self.assertFalse(room.permissions_for(self.guild.get_member(7)).connect)
        self.assertIs(self.move.await_args.args[0], room)
        self.assertIsNone(sdk.room_game(room))
        self.assertIsNone(voice_destination(room, {str(room.category_id): sdk.A.chat_id}))
        await self.transition(room.id, 8)
        utils.TEMP_VC_IDS.clear()
        utils.TEMP_VC_CHATS.clear()
        await utils.bootstrap_track_temp_vcs(self.guild, name_prefixes=[])
        self.assertEqual(utils.TEMP_VC_CHATS, {room.id: self.chat.id})
        room.name = 'TFT • 1'
        self.assertEqual(self.cog._get_control_channel(self.click(room), room.id), (self.user, room, None))
        panel = self.click(room)
        await self.cog.menu_entry(panel)
        controls = panel.response.send_message.await_args.kwargs
        self.assertTrue(controls['ephemeral'])
        self.assertNotIn(controls['view'].recruit_button, controls['view'].children)
        self.assertIsNotNone(self.cog._get_control_channel(
            self.click(self.guild.get_channel(sdk.A.chat_id)), room.id)[2])
        await self.transition(None, 8)
        self.cleanup_room.assert_any_await(room, force=True)

    async def test_central_public_draft_link_and_no_same_name_fallback(self):
        self.centralize()
        fake = self.add(85, 0, sdk.LAYOUT.chat_category_id)
        fake.name = self.chat.name
        self.assertFalse(squad_channel(fake))
        self.assertFalse(tempvc.user_can_run_tempvc(self.click(fake)))
        self.assertTrue(squad_channel(self.chat))
        with patch('cogs.squad_plans.is_verified_member', return_value=True):
            self.guild.default_role._permissions |= discord.Permissions(embed_links=True).value
            self.assertIs(lobby(self.click()), self.chat)
            self.chat.category_id = sdk.LAYOUT.active_category_id
            self.assertIsNone(lobby(self.click()))
            self.assertFalse(tempvc.user_can_run_tempvc(self.click()))
        self.centralize()
        with patch.object(config, 'PUBLIC_VOICE_LAYOUT', ''):
            self.assertFalse(squad_channel(self.chat))
            self.assertFalse(tempvc.user_can_run_tempvc(self.click()))

    async def test_central_slash_plan_reuse_and_reject_wrong_room(self):
        self.centralize()
        i = self.click()
        self.enterContext(patch.object(discord.Guild, 'fetch_member', AsyncMock(return_value=i.user)))
        await self.cog.vc_new.callback(self.cog, i)
        room = self.guild.get_channel(501)
        self.assertIn(room.mention, i.edit_original_response.await_args.kwargs['content'])
        self.assertEqual(room.category_id, sdk.LAYOUT.active_category_id)
        self.assertIs(await self.cog.room_for_plan(i), room)
        self.assertTrue(same_audience(self.chat, room))
        self.assertTrue(same_audience(self.chat, self.hub, hub=True))
        self.assertFalse(same_audience(self.guild.get_channel(sdk.A.chat_id), room))
        self.create.assert_awaited_once()
        self.move.assert_not_awaited()
        for marker in (None, sdk.A.chat_id):
            utils.TEMP_VC_CHATS[room.id] = marker
            self.assertFalse(same_audience(self.chat, room))
            with self.assertRaises(ValueError):
                await self.cog.room_for_plan(i)
        utils.TEMP_VC_CHATS[room.id] = self.chat.id
        room._fill_overwrites(dict(permission_overwrites=[sdk.grant(self.guild.id, stream=True)]))
        self.assertFalse(same_audience(self.chat, room))
        with self.assertRaises(ValueError):
            await self.cog.room_for_plan(i)

    async def test_chat_move_keeps_old_room_and_rejects_missing_destination(self):
        await self.transition(HUB, 8)
        old = self.guild.get_channel(501)
        self.centralize()
        self.assertTrue(lounge_voice.binding(self.guild).room_matches(old))
        self.assertEqual(old.category_id, PUBLIC)
        await self.transition(None, 8)
        self.guild._remove_channel(self.guild.get_channel(sdk.LAYOUT.active_category_id))
        with patch.object(discord.Member, 'send', new_callable=AsyncMock):
            await self.transition(HUB, 8)
        self.create.assert_awaited_once()
        self.move.assert_awaited_once()

    async def test_confirm_lounge_draft_rechecks_live_access_after_bot_read(self):
        self.centralize()
        self.guild.default_role._permissions |= discord.Permissions(embed_links=True).value
        for target in (self.user, self.guild.me):
            with self.subTest(target=target.id):
                self.chat._fill_overwrites(dict(permission_overwrites=[]))
                i = self.click()
                i.followup = NS(send=AsyncMock())
                book = NS(create=MagicMock(side_effect=AssertionError('unexpected create')), clock=lambda: 1)
                cog = NS(book=book, lock=asyncio.Lock(), bot=self.cog.bot)
                form = PlanForm(cog, self.chat, confirmed=True, seed={'game': '桌遊', 'start': '明天 21:30'})
                async def fetch(uid):
                    if uid == self.guild.me.id:
                        deny = sdk.grant(target.id, send_messages=False)
                        deny['type'] = 1
                        self.chat._fill_overwrites(dict(permission_overwrites=[deny]))
                    return self.guild.get_member(uid)
                with (patch('cogs.squad_plans.is_verified_member', return_value=True),
                      patch.object(discord.Guild, 'fetch_member', side_effect=fetch),
                      patch.object(discord.Guild, 'fetch_channel', return_value=self.chat),
                      patch.object(discord.Guild, 'fetch_roles', return_value=self.guild.roles)):
                    await form.on_submit(i)
                book.create.assert_not_called()
                i.followup.send.assert_awaited_once()
                self.assertTrue(i.followup.send.await_args.kwargs['ephemeral'])
                self.assertIn('原頻道' if target == self.user else 'Bot 需要', i.followup.send.await_args.args[0])

    async def test_bad_destination_never_starts_plan_attempt(self):
        self.centralize()
        active = self.guild.get_channel(sdk.LAYOUT.active_category_id)
        active.nsfw = True
        attempt = MagicMock()
        with patch.object(discord.Guild, 'fetch_member', return_value=self.user):
            for _ in range(2):
                with self.assertRaises(ValueError):
                    await self.cog.room_for_plan(self.click(), before_create=attempt)
                self.guild._remove_channel(active)
        attempt.assert_not_called()
        self.create.assert_not_awaited()

    async def test_public_plan_requires_original_route_and_rechecks_after_refresh(self):
        self.centralize()
        i = self.click()
        routes = {}
        cards = NS(state={'settings': {'routes': routes}, 'sessions': {}})
        plan = dict(id='example', owner=8, status='open', start=10, channel=self.chat.id,
                    guild=self.guild.id, game='桌遊')
        book = NS(clock=lambda: 20, begin_voice_attempt=MagicMock(),
                  link_voice=MagicMock(return_value={**plan, 'voice': 501}))
        bot = NS(get_cog={'SquadCards': cards, 'TempVC': self.cog}.get)
        cog = NS(book=book, bot=bot, refresh=AsyncMock())
        with (patch.object(discord.Guild, 'fetch_member', AsyncMock(return_value=i.user)),
              patch('cogs.squad_plans.update_room_panels'),
              patch('cogs.squad_plans.sync_community_rooms', new=AsyncMock(return_value=True))):
            routes[str(self.chat.category_id)] = self.chat.id
            with self.assertRaises(ValueError):
                await prepare_plan_voice(cog, i, plan)
            self.create.assert_not_awaited()
            routes.clear()
            routes[str(PUBLIC)] = self.chat.id
            create = self.create.side_effect
            def revoke(*args, **kwargs):
                routes.clear()
                return create(*args, **kwargs)
            self.create.side_effect = revoke
            with self.assertRaisesRegex(ValueError, '場次記錄'):
                await prepare_plan_voice(cog, i, plan)
            book.link_voice.assert_not_called()
            routes[str(PUBLIC)] = self.chat.id
            message = await prepare_plan_voice(cog, i, plan)
            self.assertIn('/501', message)
            self.assertNotIn('記錄實際場次', message)
            self.move.assert_not_awaited()
            book.link_voice.assert_called_once_with('example', 8, 501)
            routes.clear()
            with self.assertRaisesRegex(ValueError, '場次記錄'):
                await prepare_plan_voice(cog, i, {**plan, 'voice': 501})
            routes[str(PUBLIC)] = self.chat.id
            cog.refresh.side_effect = lambda _: routes.clear()
            with self.assertRaisesRegex(ValueError, '場次記錄'):
                await prepare_plan_voice(cog, i, {**plan, 'voice': 501})
            routes[str(PUBLIC)] = self.chat.id
            with patch.object(tempvc_storage, 'creator_id', return_value=7):
                with self.assertRaises(ValueError):
                    await prepare_plan_voice(cog, i, {**plan, 'voice': 501})
            cog.refresh.side_effect = lambda _: self.chat._fill_overwrites(
                dict(permission_overwrites=[sdk.grant(self.guild.id, view_channel=False)]))
            with self.assertRaises(ValueError):
                await prepare_plan_voice(cog, i, {**plan, 'voice': 501})
            self.create.assert_awaited_once()

    async def test_member_joins_once_and_controls_non_game_room_after_restart(self):
        event = await self.transition(HUB, 8)
        await self.cog.on_voice_state_update(*event)
        await self.transition(HUB, 8)
        self.create.assert_awaited_once()
        room = self.guild.get_channel(501)
        self.move.assert_awaited_once()
        self.assertIs(self.move.await_args.args[0], room)
        self.assertEqual(room.category_id, PUBLIC)
        self.assertEqual(tempvc_storage.creator_id(room.id), 8)
        self.assertNotIn(room.id, utils.TEMP_VC_CHATS)
        self.assertIsNone(voice_destination(room, {str(PUBLIC): sdk.A.chat_id}))
        self.assertIsNone(sdk.room_game(room))
        await self.transition(room.id, 8)
        utils.TEMP_VC_IDS.clear()
        await utils.bootstrap_track_temp_vcs(self.guild, name_prefixes=[])
        self.assertEqual(utils.TEMP_VC_IDS, {room.id})
        self.assertEqual(self.cog._get_control_channel(self.click(room), room.id), (self.user, room, None))
        panel = self.click(room)
        with patch('features.voice_invite_trial.visible', return_value=True):
            await self.cog.menu_entry(panel)
        controls = panel.response.send_message.await_args.kwargs
        self.assertTrue(controls['ephemeral'])
        labels = [b.label for b in controls['view'].children]
        self.assertIn('重新命名', labels)
        self.assertNotIn(controls['view'].recruit_button, controls['view'].children)
        self.assertFalse(tempvc.user_can_change_vc_limit(self.user))
        await self.transition(None, 8)
        self.cleanup_room.assert_any_await(room, force=True)

    async def test_public_slash_creates_and_reuses_without_moving(self):
        for _ in range(2):
            i = self.click()
            await self.cog.vc_new.callback(self.cog, i)
            self.assertIn('<#501>', i.edit_original_response.await_args.kwargs['content'])
        self.create.assert_awaited_once()
        self.assertEqual(self.guild.get_channel(501).category_id, PUBLIC)
        self.move.assert_not_awaited()

    async def test_spoofs_wrong_parent_denies_and_missing_configuration(self):
        fake = self.add(83, 2, PUBLIC)
        fake.name = config.TEMP_VC_HUB_NAME
        await self.transition(fake.id, 8)
        self.hub.category_id = 401
        self.hub.name = config.TEMP_VC_HUB_NAME
        await self.transition(HUB, 8)
        self.hub.category_id = 12
        await self.transition(None, 8)
        self.hub._fill_overwrites(dict(permission_overwrites=[sdk.grant(self.guild.id, connect=False)]))
        await self.transition(HUB, 8)
        self.assertFalse(tempvc.user_can_run_tempvc(self.click()))
        self.assertFalse(tempvc.user_can_run_tempvc(self.click(uid=9)))
        self.create.assert_not_awaited()
        self.move.assert_not_awaited()
        with patch.object(config, 'PUBLIC_VOICE_LAYOUT', ''):
            self.assertFalse(tempvc._is_hub_channel(self.hub))

    async def test_acl_change_during_creation_stops_move_and_schedules_cleanup(self):
        old = self.create.side_effect
        def revoke(*args, **kwargs):
            self.category._fill_overwrites(dict(permission_overwrites=[sdk.grant(self.guild.id, speak=False)]))
            return old(*args, **kwargs)
        self.create.side_effect = revoke
        await self.transition(HUB, 8)
        self.create.assert_awaited_once()
        self.move.assert_not_awaited()
        self.cleanup_room.assert_awaited_once_with(self.guild.get_channel(501), force=False)

    async def test_identity_before_and_after_move_and_rollback(self):
        self.hub.category_id = PUBLIC
        self.hub.name = config.TEMP_VC_HUB_NAME
        self.assertTrue(tempvc.user_can_run_tempvc(self.click()))
        await self.transition(HUB, 8)
        self.assertEqual(self.move.await_args.args[0].category_id, PUBLIC)
        await self.transition(None, 8)
        self.hub.category_id = 12
        self.hub.name = '閒聊開房'
        await self.transition(HUB, 8)
        self.assertEqual(self.move.await_count, 2)
        self.assertEqual(self.move.await_args.args[0].category_id, PUBLIC)
        self.hub.category_id = PUBLIC
        self.hub.name = config.TEMP_VC_HUB_NAME
        with patch.object(config, 'PUBLIC_VOICE_LAYOUT', ''):
            self.assertTrue(tempvc._is_hub_channel(self.hub))
            self.assertTrue(tempvc.user_can_run_tempvc(self.click()))

    async def test_transfer_from_game_and_back_no_cross_routing(self):
        for cid in (sdk.A.hub_id, 501, HUB, 502, sdk.B.hub_id):
            await self.transition(cid, 7)
        self.assertEqual([c.args[0].category_id for c in self.move.await_args_list], [13, PUBLIC, 13])
        self.assertEqual(tempvc_storage.game_bindings(self.guild.id), {501: sdk.A.chat_id, 503: sdk.B.chat_id})
        i = self.click(uid=7)
        await self.cog.vc_new.callback(self.cog, i)
        self.assertNotIn('<#503>', i.edit_original_response.await_args.kwargs['content'])
        self.assertEqual(self.create.await_count, 3)

    async def test_no_game_role_needed_but_original_access_required(self):
        self.category._fill_overwrites(dict(permission_overwrites=[
            sdk.grant(self.guild.id, connect=False), sdk.grant(301, connect=True)]))
        config.PUBLIC_VOICE_LAYOUT = profile(self.category, self.hub)
        await self.transition(HUB, 8)
        self.assertFalse(tempvc.user_can_run_tempvc(self.click()))
        self.create.assert_not_awaited()
        self.category._fill_overwrites(dict(permission_overwrites=[]))
        config.PUBLIC_VOICE_LAYOUT = profile(self.category, self.hub)
        self.chat._fill_overwrites(dict(permission_overwrites=[sdk.grant(self.guild.id, view_channel=False)]))
        self.assertFalse(tempvc.user_can_run_tempvc(self.click()))
        self.user.pending = True
        await self.transition(None, 8)
        await self.transition(HUB, 8)
        self.create.assert_not_awaited()

    async def test_manual_revocation_during_ownership_lookup(self):
        async def revoke(*args):
            self.hub._fill_overwrites(dict(permission_overwrites=[sdk.grant(self.guild.id, connect=False)]))
        self.cog._find_owned_room = revoke
        i = self.click()
        await self.cog.menu_entry(i)
        self.create.assert_not_awaited()
        self.assertNotIn('<#', i.edit_original_response.await_args.kwargs['content'])

    async def test_misplaced_game_chat_cannot_inherit_public_route(self):
        chat = self.guild.get_channel(sdk.A.chat_id)
        chat.category_id = PUBLIC
        self.assertTrue(tempvc.central_voice.requires_binding(chat))
        i = self.click(chat)
        await self.cog.vc_new.callback(self.cog, i)
        self.create.assert_not_awaited()
        i.response.send_message.assert_awaited_once()

    def restrict_category(self):
        self.category._fill_overwrites(dict(permission_overwrites=[
            sdk.grant(self.guild.id, connect=False), sdk.grant(301, connect=True)]))
        config.PUBLIC_VOICE_LAYOUT = profile(self.category, self.hub)

    async def test_create_includes_every_original_deny_and_grant(self):
        self.restrict_category()
        await self.transition(HUB, 7)
        self.move.assert_awaited_once()
        room = self.guild.get_channel(501)
        self.assertFalse(room.permissions_for(self.user).connect)
        self.assertEqual(room.overwrites, self.category.overwrites)

    async def test_unexpected_wider_room_is_never_used(self):
        self.restrict_category()
        create = self.create.side_effect
        def wider(*args, **kwargs):
            return dict(create(*args, **kwargs), permission_overwrites=[])
        self.create.side_effect = wider
        await self.transition(HUB, 7)
        self.move.assert_not_awaited()
        room = self.guild.get_channel(501)
        self.cleanup_room.assert_awaited_once_with(room, force=False)
        await self.transition(room.id, 7)
        self.assertIsNone(self.cog._get_control_channel(self.click(room, uid=7), room.id)[1])
        i = self.click(uid=7)
        await self.cog.vc_new.callback(self.cog, i)
        self.assertNotIn(room.mention, i.edit_original_response.await_args.kwargs['content'])

    async def test_unknown_overwrite_target_does_not_become_a_member_grant(self):
        self.category._fill_overwrites(dict(permission_overwrites=[sdk.grant(706, connect=False)]))
        config.PUBLIC_VOICE_LAYOUT = profile(self.category, self.hub)
        await self.transition(HUB, 8)
        self.create.assert_not_awaited()

    async def test_public_plan_and_slash_share_checked_room_but_not_on_acl_drift(self):
        self.restrict_category()
        i = self.click(uid=7)
        with patch.object(discord.Guild, 'fetch_member', AsyncMock(return_value=i.user)):
            room = await self.cog.room_for_plan(i)
            await self.cog.vc_new.callback(self.cog, i)
            self.assertIn(room.mention, i.edit_original_response.await_args.kwargs['content'])
            self.assertEqual(room.overwrites, self.category.overwrites)
            room._fill_overwrites(dict(permission_overwrites=[]))
            with self.assertRaises(ValueError):
                await self.cog.room_for_plan(i)
        self.move.assert_not_awaited()
        self.create.assert_awaited_once()

    async def test_live_event_requires_the_original_tracked_room(self):
        self.guild.me._roles.add(301)
        self.guild.get_role(301)._permissions |= discord.Permissions(manage_events=True).value
        await self.transition(HUB, 8)
        room = self.guild.get_channel(501)
        plan = dict(status='live', voice=room.id)
        args = (None, self.guild, self.chat, self.guild.me, plan)
        with patch.object(discord.Guild, 'fetch_channel', AsyncMock(return_value=room)):
            self.assertIs(await PlanDelivery.destination(*args), room)
            utils.untrack_temp_vc(room.id)
            self.assertIsNone(await PlanDelivery.destination(*args))

    async def test_unknown_raw_bit_stops_unrepresentable_create(self):
        row = sdk.grant(self.guild.id, connect=False)
        row['deny'] |= 1 << 60
        self.category._fill_overwrites(dict(permission_overwrites=[row]))
        config.PUBLIC_VOICE_LAYOUT = profile(self.category, self.hub)
        await self.transition(HUB, 8)
        self.create.assert_not_awaited()

    async def test_concurrent_duplicate_dispatch_and_real_cleanup(self):
        event = self.guild._update_voice_state(dict(user_id='8'), HUB)
        await asyncio.gather(*(self.cog.on_voice_state_update(*event) for _ in range(2)))
        self.move.assert_awaited_once()
        room = self.guild.get_channel(501)
        self.state.http.delete_channel = AsyncMock()
        with patch('cogs.tempvc.get_timeout_seconds', return_value=0):
            await REAL_CLEANUP(room)
            await asyncio.gather(*utils._PENDING_DELETE_TASKS.values())
        self.state.http.delete_channel.assert_awaited_once()
        self.assertFalse(utils.is_temp_vc_id(room.id))
        self.assertNotIn(HUB, tempvc_storage.tracked_ids(self.guild.id))

    async def test_event_destination_uses_original_id_and_view_acl(self):
        self.guild.me._roles.add(301)
        self.guild.get_role(301)._permissions |= discord.Permissions(manage_events=True).value
        other = self.add(84, 2, PUBLIC)
        other.name = config.TEMP_VC_HUB_NAME
        with patch.object(discord.Guild, 'fetch_channels', AsyncMock(side_effect=discord.InvalidData('unknown type'))), \
             patch.object(discord.Guild, 'fetch_channel', AsyncMock(return_value=self.hub)) as fetch:
            voice = await PlanDelivery.destination(None, self.guild, self.chat, self.guild.me, {'status':'open'})
        fetch.assert_awaited_once_with(HUB)
        self.assertIs(voice, self.hub)
        self.assertFalse(same_audience(self.chat, other, hub=True))
        self.chat._fill_overwrites(dict(permission_overwrites=[sdk.grant(self.guild.id, view_channel=False)]))
        self.assertFalse(same_audience(self.chat, self.hub, hub=True))

    def test_reject_ambiguous_configuration(self):
        for value in (True, '81', 0, HUB, sdk.A.hub_id, config.PUBLIC_CHAT_CHANNEL_ID, sdk.LAYOUT.active_category_id):
            with self.subTest(value=value), self.assertRaises(ValueError):
                lounge_voice.parse(json.dumps([value, HUB, '0'*64]), sdk.LAYOUT)
        for value in ('{}', 'not json', '[]', '[81,82,""]'):
            with self.assertRaises(ValueError):
                lounge_voice.parse(value, sdk.LAYOUT)

    def order_rows(self):
        rows = [sdk.channel(PUBLIC, 4)]
        for pos, cid in enumerate((sdk.B.hub_id, sdk.A.hub_id, HUB), 4):
            self.guild.get_channel(cid).position = pos
            row = sdk.channel(cid, 2, 12, [sdk.grant(self.guild.id, stream=False)] if cid == HUB else [])
            rows.append(dict(row, position=pos))
        self.state.http.get_all_guild_channels.return_value = rows
        return rows

    async def test_order_restored_by_voice_reorder_without_changing_game_order(self):
        self.order_rows()
        await self.cog.on_guild_channel_update(NS(position=3, category_id=12), self.hub)
        update = self.state.http.bulk_channel_update
        update.assert_awaited_once()
        self.assertEqual(update.await_args.args[1], [dict(id=HUB, position=4),
            dict(id=sdk.B.hub_id, position=5), dict(id=sdk.A.hub_id, position=6)])
        self.hub.position = 3
        await tempvc._order_temp_channels(self.guild, 12)
        await tempvc._order_temp_channels(self.guild, PUBLIC)
        update.assert_awaited_once()

    async def test_no_order_write_on_drift_unknown_or_missing(self):
        for reason in ('extra', 'acl', 'position', 'missing', 'duplicate'):
            with self.subTest(reason=reason):
                rows = self.order_rows()
                if reason == 'extra':
                    rows.append(sdk.channel(999, 2, 12))
                elif reason == 'acl':
                    rows[-1]['permission_overwrites'] = []
                elif reason == 'position':
                    rows[-1]['position'] += 1
                elif reason == 'duplicate':
                    rows[-1]['position'] = self.hub.position = 5
                else:
                    rows.pop()
                await tempvc._order_temp_channels(self.guild, 12)
                self.state.http.bulk_channel_update.assert_not_awaited()

    async def test_order_for_all_eleven_game_hubs(self):
        from pathlib import Path
        import tomllib
        from features.central_layout import production_layout
        settings = tomllib.loads((Path(__file__).resolve().parents[1] / 'fly.toml').read_text())['env']
        layout = production_layout(settings['CENTRAL_GAME_LAYOUT'])
        self.assertEqual(len(layout.games), 11)
        self.add(layout.hub_category_id, 4)
        rows = [sdk.channel(PUBLIC, 4)]
        games = [g.hub_id for g in reversed(layout.games)]
        for pos, cid in enumerate(games, 1):
            self.add(cid, 2, layout.hub_category_id).position = pos
            rows.append(dict(sdk.channel(cid, 2, layout.hub_category_id), position=pos))
        self.hub.category_id = layout.hub_category_id
        self.hub.position = 12
        rows.append(dict(sdk.channel(HUB, 2, layout.hub_category_id,
                                     [sdk.grant(self.guild.id, stream=False)]), position=12))
        self.state.http.get_all_guild_channels.return_value = rows
        with patch('features.central_layout.PRODUCTION', layout):
            await tempvc._order_temp_channels(self.guild, layout.hub_category_id)
            changes = self.state.http.bulk_channel_update.await_args.args[1]
            self.assertEqual([c['id'] for c in changes], [HUB, *games])
            self.assertEqual([c['position'] for c in changes], list(range(1, 13)))
