"""Exercise new-room joins, the room chat post and its private control callback offline."""
import asyncio
from datetime import timedelta
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ui.view import ViewStore

import test_central_voice as sdk
from cogs.tempvc import TempVC, RoomMenuEntry, TempVCControlView
from features import tempvc_storage
import utils


class RoomMenuTests(unittest.IsolatedAsyncioTestCase):
    create_payload = sdk.CentralVoiceTests.create_payload
    async def wait_for_menu(self):
        await asyncio.gather(*(task for _, task, _ in self.cog._room_menu_tasks.values()))

    async def transition(self, cid, uid=7):
        event = await sdk.CentralVoiceTests.transition(self, cid, uid)
        await self.wait_for_menu()
        return event

    interaction = sdk.CentralVoiceTests.interaction

    def setUp(self):
        sdk.CentralVoiceTests.setUp(self)
        self.enterContext(patch("cogs.tempvc.ROOM_MENU_DELAY_SECONDS", 0))
        self.bot = self.cog.bot
        self.bot.get_channel.side_effect = self.guild.get_channel
        self.bot.get_cog.return_value = None
        self.guild.default_role._permissions |= discord.Permissions(
            send_messages=True, read_message_history=True).value
        self.send = self.enterContext(patch.object(discord.VoiceChannel, "send", autospec=True))

    async def open_hub(self):
        await self.transition(sdk.A.hub_id)
        self.send.assert_not_awaited()
        return self.guild.get_channel(501)

    def click(self, room, uid=7):
        i = self.interaction(uid=uid)
        i.channel = room
        i.channel_id = room.id
        i.message = NS(author=self.guild.me, channel=room)
        i.response = NS(is_done=lambda: False, send_message=AsyncMock())
        return i

    async def test_leave_and_return_restarts_the_entire_delay(self):
        room = await self.open_hub()
        with patch("cogs.tempvc.ROOM_MENU_DELAY_SECONDS", 5):
            await sdk.CentralVoiceTests.transition(self, room.id)
            await asyncio.sleep(0)
            self.send.assert_not_awaited()
            task = self.cog._room_menu_tasks[room.id][1]
            await sdk.CentralVoiceTests.transition(self, None)
        await sdk.CentralVoiceTests.transition(self, room.id)
        replacement = self.cog._room_menu_tasks[room.id][1]
        self.assertIsNot(task, replacement)
        with self.assertRaises(asyncio.CancelledError):
            await task
        await replacement
        self.send.assert_awaited_once()
        self.assertFalse(self.cog._room_menu_tasks)

    async def test_batched_move_away_and_back_during_delay_restarts(self):
        room = await self.open_hub()
        await sdk.CentralVoiceTests.transition(self, room.id)
        events = [self.guild._update_voice_state(dict(user_id="7"), cid)
                  for cid in (sdk.B.hub_id, room.id)]
        for event in events:
            await self.cog.on_voice_state_update(*event)
        self.send.assert_not_awaited()
        await self.wait_for_menu()
        self.send.assert_awaited_once()

    async def test_early_arrival_then_batched_return_replaces_the_original_timer(self):
        room = await self.open_hub()
        self.cog._pending_room_menus.clear()
        await sdk.CentralVoiceTests.transition(self, room.id)
        self.cog._arm_room_menu(room, self.user.id, sdk.A)
        initial = self.cog._room_menu_tasks[room.id][1]
        events = [self.guild._update_voice_state(dict(user_id="7"), cid)
                  for cid in (sdk.B.hub_id, room.id)]
        for event in events:
            await self.cog.on_voice_state_update(*event)
        self.assertIsNot(initial, self.cog._room_menu_tasks[room.id][1])
        self.send.assert_not_awaited()
        await self.wait_for_menu()
        self.send.assert_awaited_once()

    async def test_permission_is_rechecked_when_delay_finishes(self):
        room = await self.open_hub()
        await sdk.CentralVoiceTests.transition(self, room.id)
        self.send.assert_not_awaited()
        self.user._roles.remove(sdk.A.role_id)
        await self.wait_for_menu()
        self.send.assert_not_awaited()

    async def test_other_member_leaving_and_mute_do_not_reset_the_timer(self):
        room = await self.open_hub()
        await sdk.CentralVoiceTests.transition(self, room.id, uid=8)
        await sdk.CentralVoiceTests.transition(self, room.id)
        task = self.cog._room_menu_tasks[room.id][1]
        await sdk.CentralVoiceTests.transition(self, None, uid=8)
        await sdk.CentralVoiceTests.transition(self, room.id)
        self.assertIs(self.cog._room_menu_tasks[room.id][1], task)
        await task
        self.send.assert_awaited_once()

    async def test_disconnect_cancels_waiting_tag(self):
        room = await self.open_hub()
        await sdk.CentralVoiceTests.transition(self, room.id)
        await self.cog.on_disconnect()
        await asyncio.sleep(0)
        self.assertFalse(self.cog._room_menu_tasks)
        self.send.assert_not_awaited()

    async def test_hub_arrival_sends_to_room_only_and_mentions_only_opener(self):
        room = await self.open_hub()
        await self.transition(room.id)
        self.send.assert_awaited_once()
        (dest, text), options = self.send.await_args
        self.assertIs(dest, room)
        self.assertEqual(text.count(self.user.mention), 1)
        self.assertNotIn(room.name, text)
        self.assertEqual(options["allowed_mentions"].to_dict(), {"users": [7], "parse": []})
        self.assertEqual(options["nonce"], "vc:501")
        self.assertEqual([b.label for b in options["view"].children], ["房控選單"])
        await self.transition(room.id)
        await self.transition(None)
        await self.transition(room.id)
        self.send.assert_awaited_once()

    async def test_manual_room_waits_for_creator_even_if_another_member_arrives_first(self):
        await self.cog._create_default_room(self.interaction())
        self.guild.get_member(8)._roles.add(sdk.A.role_id)
        await self.transition(501, uid=8)
        await self.transition(None, uid=8)
        self.send.assert_not_awaited()
        event = self.guild._update_voice_state(dict(user_id="7"), 501)
        await asyncio.gather(*(self.cog.on_voice_state_update(*event) for _ in range(2)))
        await self.wait_for_menu()
        self.send.assert_awaited_once()
        await self.cog._create_default_room(self.interaction())
        await self.transition(None)
        await self.transition(501)
        self.send.assert_awaited_once()

    async def test_plan_open_and_reuse_dont_send_until_actual_entry(self):
        room = await self.cog.room_for_plan(self.interaction(), before_create=MagicMock())
        self.send.assert_not_awaited()
        await self.transition(room.id)
        self.send.assert_awaited_once()
        self.assertIs(await self.cog.room_for_plan(self.interaction(), before_create=MagicMock()), room)
        self.send.assert_awaited_once()
        self.move.assert_not_awaited()

    async def test_only_the_owner_in_the_original_room_can_open_private_controls(self):
        room = await self.open_hub()
        await self.transition(room.id)
        entry = RoomMenuEntry(self.cog)
        self.assertTrue(entry.is_persistent())
        self.assertEqual(entry.open_menu.custom_id, self.send.await_args.kwargs["view"].children[0].custom_id)
        owner = self.click(room)
        await entry.open_menu.callback(owner)
        reply = owner.response.send_message.await_args.kwargs
        self.assertTrue(reply["ephemeral"])
        self.assertIsInstance(reply["view"], TempVCControlView)
        self.assertEqual(reply["view"].channel_id, room.id)
        self.guild.get_member(8)._roles.add(sdk.A.role_id)
        await self.transition(room.id, uid=8)
        other = self.click(room, 8)
        wrong = self.click(room)
        wrong.message.author = self.guild.get_member(8)
        for denied in (other, wrong):
            await self.assert_denied(entry, denied)
        self.user._roles.remove(sdk.A.role_id)
        await self.assert_denied(entry, self.click(room))
        self.user._roles.add(sdk.A.role_id)
        await self.transition(sdk.B.hub_id)
        await self.transition(502)
        await self.assert_denied(entry, self.click(room))
        self.assertEqual([c.args[0].id for c in self.send.await_args_list], [501, 502])

    async def assert_denied(self, entry, interaction):
        await entry.open_menu.callback(interaction)
        reply = interaction.response.send_message.await_args.kwargs
        self.assertTrue(reply["ephemeral"])
        self.assertNotIn("view", reply)

    async def test_rejoin_can_receive_unsent_prompt_after_role_restored(self):
        room = await self.open_hub()
        self.user._roles.remove(sdk.A.role_id)
        await self.transition(room.id)
        self.send.assert_not_awaited()
        self.user._roles.add(sdk.A.role_id)
        await self.transition(None)
        await self.transition(room.id)
        self.send.assert_awaited_once()

    async def test_new_visit_after_send_permission_restored(self):
        room = await self.open_hub()
        flag = discord.Permissions.send_messages.flag
        self.guild.default_role._permissions &= ~flag
        await self.transition(room.id)
        self.send.assert_not_awaited()
        self.guild.default_role._permissions |= flag
        await self.transition(None)
        self.cleanup_room.assert_awaited_once_with(room, force=True)
        await self.transition(room.id)
        self.send.assert_awaited_once()

    async def test_uncertain_delivery_never_sends_twice(self):
        room = await self.open_hub()
        self.send.side_effect = TimeoutError("sensitive test payload")
        with self.assertLogs("con9sole-bartender.tempvc", "WARNING") as logs:
            await self.transition(room.id)
        self.assertNotIn("sensitive", str(logs.output))
        await self.transition(None)
        await self.transition(room.id)
        self.send.assert_awaited_once()

    async def test_batched_arrival_and_disconnect_wait_for_new_visit(self):
        room = await self.open_hub()
        events = [self.guild._update_voice_state(dict(user_id="7"), cid)
                  for cid in (room.id, None)]
        self.assertIs(events[0][2], events[1][2])
        for event in events:
            await self.cog.on_voice_state_update(*event)
        self.assertIn(room.id, self.cog._pending_room_menus)
        self.send.assert_not_awaited()
        await self.transition(room.id)
        self.send.assert_awaited_once()

    async def test_departure_before_create_response_still_allows_rejoin(self):
        async def delayed(*args, **kwargs):
            row = self.create_payload(*args, **kwargs)
            self.guild._add_channel(discord.VoiceChannel(guild=self.guild, state=self.state, data=row))
            await self.transition(row["id"])
            await self.transition(None)
            return row

        self.create.side_effect = delayed
        await self.cog._create_default_room(self.interaction())
        self.send.assert_not_awaited()
        await self.transition(501)
        self.send.assert_awaited_once()

    async def test_unrelated_early_exit_does_not_consume_prompt(self):
        async def delayed(*args, **kwargs):
            row = self.create_payload(*args, **kwargs)
            self.guild._add_channel(discord.VoiceChannel(guild=self.guild, state=self.state, data=row))
            await self.transition(row["id"], uid=8)
            await self.transition(None, uid=8)
            return row

        self.create.side_effect = delayed
        room = await self.open_hub()
        await self.transition(room.id)
        self.send.assert_awaited_once()

    async def test_early_owner_join_and_late_gateway_notification_share_one_claim(self):
        room = await self.open_hub()
        self.cog._pending_room_menus.clear()
        event = self.guild._update_voice_state(dict(user_id="7"), room.id)
        self.cog._arm_room_menu(room, self.user.id, sdk.A)
        await self.wait_for_menu()
        self.send.assert_awaited_once()
        await self.cog.on_voice_state_update(*event)
        self.send.assert_awaited_once()

    async def test_lost_binding_or_stale_owner_cannot_ping(self):
        room = await self.open_hub()
        with patch.object(tempvc_storage, "creator_id", return_value=8):
            await self.transition(room.id)
        await self.transition(sdk.B.hub_id)
        utils.TEMP_VC_CHATS[502] = sdk.A.chat_id
        await self.transition(502)
        self.send.assert_not_awaited()

    async def test_persistent_entry_rebinds_existing_card_without_another_mention(self):
        room = await self.open_hub()
        await self.transition(room.id)
        view = self.send.await_args.kwargs["view"]
        self.assertTrue(view.is_finished())
        self.assertEqual(view.to_components()[0]["components"][0]["label"], "房控選單")
        replacement = TempVC(self.bot)
        with patch.object(replacement, "_start_after_ready", new_callable=AsyncMock):
            await replacement.cog_load()
            try:
                handler = self.bot.add_view.call_args.args[0]
                self.assertTrue(handler.is_persistent())
                self.assertEqual(handler.open_menu.custom_id, view.open_menu.custom_id)
                i = self.click(room)
                await handler.open_menu.callback(i)
                self.assertTrue(i.response.send_message.await_args.kwargs["ephemeral"])
            finally:
                await replacement.cog_unload()
            self.assertTrue(handler.is_finished())
        self.send.assert_awaited_once()

    async def restart_panel(self):
        room = await self.open_hub()
        await self.transition(room.id)
        first = self.click(room)
        await RoomMenuEntry(self.cog).open_menu.callback(first)
        panel = first.response.send_message.await_args.kwargs["view"]
        # No in-memory owners, bindings, original view or webhook carried over.
        utils.TEMP_VC_CHATS.clear()
        utils.TEMP_VC_IDS.clear()
        store = ViewStore(self.state)
        self.bot.add_dynamic_items.side_effect = store.add_dynamic_items
        self.bot.remove_dynamic_items.side_effect = store.remove_dynamic_items
        self.bot.add_view.side_effect = store.add_view
        self.bot.is_ready.return_value = True
        self.cog = TempVC(self.bot)
        self.bot.get_cog.side_effect = lambda name: self.cog if name == "TempVC" else None
        with patch.object(self.cog, "_start_after_ready", new_callable=AsyncMock):
            await self.cog.cog_load()
        self.addAsyncCleanup(self.cog.cog_unload)
        await utils.bootstrap_track_temp_vcs(self.guild, name_prefixes=[])
        self.cog._bootstrapped = True
        return room, panel, store

    def panel_click(self, room, panel, uid=7, age=40):
        i = self.click(room, uid)
        i.client = self.bot
        i.response.edit_message = AsyncMock()
        i.response.send_modal = AsyncMock()
        i.created_at = discord.utils.utcnow()
        i.message.created_at = i.created_at - timedelta(seconds=age)
        i.message.interaction_metadata = NS(user=self.user)
        i.message.flags = NS(ephemeral=True, components_v2=False)
        i.message.id = 901
        i.message.components = [discord.components.ActionRow(row) for row in panel.to_components()]
        i.data = {}
        return i

    async def press(self, store, button, interaction):
        tasks = []
        with patch.object(store, 'add_task', side_effect=tasks.append):
            store.dispatch_view(2, button.custom_id, interaction)
        self.assertTrue(tasks)
        await asyncio.gather(*tasks)

    async def test_cold_restart_redraws_same_private_message_without_replaying_delete(self):
        room, panel, store = await self.restart_panel()
        room.name, room.user_limit = '最新房名', 11
        click = self.panel_click(room, panel)
        with patch.object(self.cog, 'delete_temp_vc_from_control', new_callable=AsyncMock) as delete:
            await self.press(store, panel.delete_button, click)
            delete.assert_not_awaited()
        click.response.edit_message.assert_awaited_once()
        click.response.send_message.assert_not_awaited()
        reply = click.response.edit_message.await_args.kwargs
        self.assertIn('最新房名', reply['content'])
        self.assertIn('11', reply['content'])
        self.assertEqual(reply['allowed_mentions'].to_dict(), {'parse': []})
        fresh = reply['view']
        self.assertEqual(fresh.channel_id, room.id)
        self.assertEqual(tempvc_storage.creator_id(room.id), self.user.id)
        self.assertNotEqual(fresh.delete_button.custom_id, panel.delete_button.custom_id)
        self.assertTrue(all(len(b.custom_id) <= 100 for b in fresh.children if b.custom_id))
        store.add_view(fresh, message_id=click.message.id)
        live = self.panel_click(room, fresh)
        await self.press(store, fresh.rename_button, live)
        live.response.send_modal.assert_awaited_once()
        live.response.edit_message.assert_not_awaited()
        live.response.send_message.assert_not_awaited()
        fresh.stop()
        self.send.assert_awaited_once()

    async def test_restart_recovery_denies_expired_wrong_or_unverified_panel(self):
        room, panel, store = await self.restart_panel()
        for case in ('expired', 'other', 'metadata', 'foreign', 'public', 'offline', 'revoked', 'left'):
            with self.subTest(case=case):
                i = self.panel_click(room, panel, uid=8 if case == 'other' else 7,
                                     age=600 if case == 'expired' else 20)
                if case == 'metadata':
                    i.message.interaction_metadata = None
                if case == 'foreign':
                    i.message.author = self.guild.get_member(8)
                if case == 'public':
                    i.message.flags.ephemeral = False
                if case == 'revoked':
                    self.user._roles.remove(sdk.A.role_id)
                if case == 'left':
                    self.user._roles.add(sdk.A.role_id)
                    await self.transition(None)
                self.cog._gateway_offline = case == 'offline'
                await self.press(store, panel.rename_button, i)
                i.response.edit_message.assert_not_awaited()
                i.response.send_modal.assert_not_awaited()
                if case in ('foreign', 'public'):
                    i.response.send_message.assert_not_awaited()
                else:
                    self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])
        self.send.assert_awaited_once()

    async def test_restored_rooms_never_rearm_and_deleted_rooms_clear_pending(self):
        room = await self.open_hub()
        await self.cog.on_guild_channel_delete(room)
        self.assertFalse(self.cog._pending_room_menus)
        self.cog = TempVC(self.bot)
        await utils.bootstrap_track_temp_vcs(self.guild, name_prefixes=[])
        await self.transition(room.id)
        self.send.assert_not_awaited()
        self.assertEqual(tempvc_storage.creator_id(room.id), 7)
