"""Simulated discord.py interactions, users, voice states, HTTP and temporary SQLite."""
import asyncio
import sqlite3
from copy import copy
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch, AsyncMock

import discord

import config
from cogs.tempvc import MusicButton, _empty_for_cleanup
from features import music_overlay as acl, room_music as music, tempvc_storage as store, central_voice
import test_central_voice as sdk
import test_lounge_voice as lounge


class MusicTests(unittest.IsolatedAsyncioTestCase):
    setUp = lounge.LoungeTests.setUp
    add = lounge.LoungeTests.add
    click = lounge.LoungeTests.click
    centralize = lounge.LoungeTests.centralize
    create_payload = lounge.LoungeTests.create_payload
    transition = lounge.LoungeTests.transition

    async def asyncSetUp(self):
        self.enterContext(patch.object(acl, 'current', None))
        self.enterContext(patch.object(music, 'APPROVED_TEMPLATES', {config.PUBLIC_CHAT_CHANNEL_ID, sdk.A.chat_id}))
        self.guild.default_role._permissions |= discord.Permissions(use_voice_activation=True).value
        self.room = await lounge.LoungeTests.music_lounge(self, original=[
            sdk.grant(self.guild.id,connect=False), sdk.grant(301,connect=True),
            dict(sdk.grant(8,connect=True),type=1),
            dict(sdk.grant(99,connect=True,manage_roles=True),type=1)])
        # music_lounge installs a synthetic monotonic clock in the listener.
        # Use the same epoch for lease creation and the watchdog, including
        # when the CI runner has been up for less than 100 seconds.
        self.enterContext(patch.object(music, 'time', self.clock))
        self.bot = self.guild.get_member(acl.JOCKIE)
        role = discord.Role(guild=self.guild,state=self.state,data=dict(
            id=555,name='Music',managed=True,tags=dict(bot_id=str(acl.JOCKIE)),
            permissions=discord.Permissions(manage_channels=True,stream=True).value))
        self.guild._add_role(role)
        self.bot._roles.append(role.id)
        self.cog.bot.is_ready.return_value = True
        self.cog.bot.get_guild.return_value = self.guild
        self.service = self.cog._access
        self.original = acl.rows(self.room)
        self.i = self.click(self.room)
        self.i.id = 42
        self.i.message = NS(author=self.guild.me, flags=NS(ephemeral=True))
        self.fetch = self.enterContext(patch.object(discord.Guild,'fetch_channel',AsyncMock(
            side_effect=lambda cid:copy(self.guild.get_channel(cid)))))
        self.write = self.enterContext(patch.object(discord.VoiceChannel,'set_permissions',
                                                   AsyncMock(side_effect=self.apply)))
        self.addCleanup(self.stop_watch)

    def stop_watch(self):
        if self.service.cleanup:
            self.service.cleanup.cancel()
        if self.service.task:
            self.service.task.cancel()

    def apply(self, target, *, overwrite, reason):
        self.assertIs(target,self.bot)
        rows=[row for row in acl.rows(self.room) if row[:2]!=acl.ROW[:2]]
        if overwrite:
            rows.append((1,target.id,*(p.value for p in overwrite.pair())))
        self.room._fill_overwrites(dict(permission_overwrites=[
            dict(id=i,type=t,allow=a,deny=d) for t,i,a,d in rows]))

    def change(self, op=0):
        return self.service.change(self.i, self.room.id, self.user.id, op)

    async def test_private_controls_and_exact_reversal(self):
        await self.cog.open_control_panel_from_menu(self.i)
        kw = self.i.response.send_message.await_args.kwargs
        self.assertTrue(kw['ephemeral'])
        first = next(b for b in kw['view'].children if isinstance(b,MusicButton))
        await first.callback(self.i)
        ask=self.i.response.send_message.await_args.kwargs
        self.assertTrue(ask['ephemeral'])
        self.write.assert_not_awaited()
        await ask['view'].children[0].callback(self.i)
        result=self.i.edit_original_response.await_args.kwargs
        self.assertEqual(result['content'],music.GUIDE)
        self.assertEqual(acl.individual(self.room),(acl.ROW,))
        self.assertEqual(self.room.permissions_for(self.bot).value & acl.CHANNEL,acl.REQUIRED)
        self.assertFalse(_empty_for_cleanup(self.room))
        self.assertTrue(self.cog._get_control_channel(self.i,self.room.id)[1])
        await result['view'].children[0].callback(self.i)
        self.assertIsNone(store.pending_music())
        self.assertEqual(acl.rows(self.room),self.original)
        self.assertEqual(self.write.await_count,2)

    async def test_legacy_default_never_written_or_accepted_on_an_app(self):
        old = 1 << 47
        self.guild.default_role._permissions |= old
        self.assertEqual(await self.change(), music.GUIDE)
        self.assertFalse((acl.ROW[2] | acl.ROW[3]) & old)
        self.assertEqual(await self.change(42), music.STOPPED)
        self.assertEqual(acl.rows(self.room), self.original)
        self.guild.get_role(555)._permissions |= old
        self.assertEqual(await self.change(), music.BLOCKED)
        self.guild.default_role._permissions |= 1 << 60
        self.guild.get_role(555)._permissions &= ~old
        self.assertEqual(await self.change(), music.BLOCKED)
        self.assertEqual(self.write.await_count, 2)

    async def test_unknown_channel_bits_even_legacy_are_blocked(self):
        self.room._overwrites[0].deny |= 1 << 47
        self.assertFalse(music._safe_mask(self.room, self.bot))
        self.write.assert_not_awaited()

    async def test_game_editor_only_new_room_private_controls_and_expiry(self):
        editor = sdk.CentralVoiceTests.add_bot_role(self, central_voice._BARTENDER_ROLE)
        editor._permissions = discord.Permissions.manage_roles.flag
        self.guild.default_role._permissions |= 1 << 47
        self.guild.get_role(555)._permissions |= discord.Permissions(
            bypass_slowmode=True, read_message_history=True, connect=True).value
        parent, previous = central_voice.creation_target(self.guild, sdk.A)
        hub = self.guild.get_channel(sdk.A.hub_id)
        old = [acl.rows(c) for c in (self.room, parent, hub)]
        await self.transition(sdk.A.hub_id, 7)
        await self.transition(502, 7)
        self.assertEqual(old, [acl.rows(c) for c in (self.room, parent, hub)])
        self.room = self.guild.get_channel(502)
        self.assertIsNone(previous[self.guild.me].manage_roles)
        previous[self.guild.me].manage_roles = True
        self.assertEqual(self.room.overwrites, previous)
        self.assertFalse(self.room.permissions_for(self.guild.get_member(8)).connect)
        self.assertFalse(self.room.permissions_for(self.bot).connect)
        self.assertFalse(self.room.permissions_for(self.guild.get_member(7)).manage_roles)
        before = acl.rows(self.room)
        self.i = self.click(self.room, 7)
        self.i.id = 93
        self.i.message = NS(author=self.guild.me, flags=NS(ephemeral=True))
        await self.cog.open_control_panel_from_menu(self.i)
        menu = self.i.response.send_message.await_args.kwargs
        self.assertTrue(menu['ephemeral'])
        button = next(b for b in menu['view'].children if isinstance(b, MusicButton))
        await button.callback(self.i)
        self.write.assert_not_awaited()
        await self.i.response.send_message.await_args.kwargs['view'].children[0].callback(self.i)
        self.assertEqual(self.i.edit_original_response.await_args.kwargs['content'], music.GUIDE)
        self.assertEqual(self.room.permissions_for(self.bot).value & acl.CHANNEL, acl.REQUIRED)
        self.assertEqual(central_voice.room_game(self.room), sdk.A)
        self.service.live.started -= 31
        await self.service.check(self.guild, self.service.live)
        self.assertEqual(acl.rows(self.room), before)
        self.assertIsNone(store.pending_music())

    async def test_no_editor_on_unverified_or_unapproved_room(self):
        def check(game=sdk.A):
            _, grants = music.game_creation_target(self.guild, game)
            self.assertIsNone(grants[self.guild.me].manage_roles)
        editor = sdk.CentralVoiceTests.add_bot_role(self, central_voice._BARTENDER_ROLE)
        check()
        editor._permissions = discord.Permissions.manage_roles.flag
        check(sdk.B)
        with patch.object(music, 'APPROVED_TEMPLATES', frozenset()):
            check()
        self.bot._roles.append(301)
        check()
        self.bot._roles.remove(301)
        editor.tags = None
        check()
        self.write.assert_not_awaited()

    async def test_foreign_or_ineligible_blocked(self):
        for member in [7,9]:
            self.assertIsNone(self.service.action(self.room,member))
        self.i.user=self.guild.get_member(7)
        self.assertEqual(await self.change(),music.BLOCKED)
        self.i.user=self.user
        self.room.user_limit=1
        self.assertEqual(await self.change(),music.BLOCKED)
        self.room.user_limit=32
        self.bot._roles.append(301)
        self.assertEqual(await self.change(),music.BLOCKED)
        self.bot._roles.remove(301)
        self.room.nsfw=True
        self.assertEqual(await self.change(),music.BLOCKED)
        self.room.nsfw=False
        self.guild.get_role(555)._permissions |= discord.Permissions.administrator.flag
        self.assertEqual(await self.change(),music.BLOCKED)
        self.write.assert_not_awaited()

    async def test_serial_and_stale_close(self):
        self.assertCountEqual(await asyncio.gather(self.change(), self.change()),[music.GUIDE,music.BLOCKED])
        self.assertEqual(await self.change(42),music.STOPPED)
        self.i.id=45
        self.assertEqual(await self.change(),music.GUIDE)
        self.assertEqual(await self.change(42),music.BLOCKED)
        self.assertEqual(store.pending_music(),(501,45))
        self.assertEqual(await self.change(45),music.STOPPED)

    async def test_expire_before_join(self):
        self.assertEqual(await self.change(),music.GUIDE)
        self.clock.monotonic.return_value += 29
        await self.service.check(self.guild,self.service.live)
        self.assertIsNotNone(self.service.live)
        self.clock.monotonic.return_value += 1
        await self.service.check(self.guild,self.service.live)
        self.assertEqual(acl.rows(self.room),self.original)

    async def test_deadline_never_moves_a_connected_bot(self):
        self.assertEqual(await self.change(),music.GUIDE)
        await self.transition(501,acl.JOCKIE)
        await self.service.check(self.guild,self.service.live)
        self.clock.monotonic.return_value += 1799
        await self.service.check(self.guild,self.service.live)
        self.assertIsNotNone(self.service.live)
        self.clock.monotonic.return_value += 1
        await self.service.check(self.guild,self.service.live)
        self.assertEqual(acl.rows(self.room),self.original)
        self.assertIn(acl.JOCKIE,self.room.voice_states)
        self.assertEqual(self.move.await_count,1)

    async def test_owner_leaving_revokes(self):
        self.assertEqual(await self.change(),music.GUIDE)
        await self.transition(None,8)
        self.assertEqual(acl.rows(self.room),self.original)
        self.assertFalse(store.pending_music())

    async def _rapid_return(self, uid):
        self.add(656, 2, sdk.LAYOUT.active_category_id)
        self.assertEqual(await self.change(), music.GUIDE)
        await self.transition(501, acl.JOCKIE)
        self.assertTrue(self.service.live.joined)
        events = [self.guild._update_voice_state(dict(user_id=str(uid)), cid)
                  for cid in (656, 501)]
        self.assertIs(events[0][2], events[1][2])
        for event in events:
            await self.cog.on_voice_state_update(*event)
        self.assertEqual(acl.rows(self.room), self.original)
        self.assertIsNone(store.pending_music())
        self.assertIsNone(self.service.live)

    async def test_owner_rapid_return(self):
        await self._rapid_return(self.user.id)

    async def test_music_rapid_return(self):
        await self._rapid_return(acl.JOCKIE)

    async def test_cache_observed_before_first_join_event(self):
        self.assertEqual(await self.change(), music.GUIDE)
        event = self.guild._update_voice_state(dict(user_id=str(acl.JOCKIE)), 501)
        lease = self.service.live
        await self.service.check(self.guild, lease)
        self.assertTrue(lease.joined)
        lease.started -= 31
        await self.cog.on_voice_state_update(*event)
        self.assertIs(self.service.live, lease)
        self.assertEqual(self.write.await_count, 1)
        await self.transition(None, acl.JOCKIE)
        self.assertIsNone(self.service.live)
        self.assertEqual(acl.rows(self.room), self.original)

    async def test_contradictory_bot_role_never_authorizes(self):
        self.guild.get_role(555).managed = False
        self.assertIsNone(self.service.action(self.room, self.user.id))
        self.assertEqual(await self.change(), music.BLOCKED)
        self.write.assert_not_awaited()

    async def test_restart_does_not_reopen(self):
        self.assertEqual(await self.change(),music.GUIDE)
        self.stop_watch()
        acl.current=None
        recovered=music.MusicAccess(self.cog)
        await recovered.recover(self.guild)
        self.assertEqual(acl.rows(self.room),self.original)
        self.assertFalse(store.pending_music())

    async def test_manual_edit_never_overwritten(self):
        self.assertEqual(await self.change(),music.GUIDE)
        self.apply(self.bot,overwrite=discord.PermissionOverwrite(connect=False),reason='manual')
        self.assertFalse(lounge.lounge_voice.binding(self.guild).room_matches(self.room))
        self.assertEqual(await self.change(42),music.PENDING)
        self.assertEqual(self.write.await_count,1)
        self.assertEqual(store.pending_music(),(501,42))

    async def test_gateway_loss_invalidates(self):
        self.assertEqual(await self.change(),music.GUIDE)
        await self.cog.on_disconnect()
        await self.cog.on_resumed()
        self.assertEqual(acl.rows(self.room),self.original)
        self.assertFalse(store.pending_music())

    async def test_unreviewed_route_no_button_or_write(self):
        with patch.object(music, 'APPROVED_TEMPLATES', frozenset()):
            self.assertIsNone(self.service.action(self.room,self.user.id))
            self.assertEqual(await self.change(),music.BLOCKED)
            self.write.assert_not_awaited()

    async def test_unknown_outcome_cleaned_by_exact_readback(self):
        async def uncertain(target,*,overwrite,reason):
            self.apply(target,overwrite=overwrite,reason=reason)
            if overwrite:
                raise TimeoutError()
        self.write.side_effect=uncertain
        self.assertEqual(await self.change(),music.STOPPED)
        self.assertEqual(self.write.await_count,2)
        self.assertEqual(acl.rows(self.room),self.original)

    async def test_late_write_cannot_be_mistaken_for_negative_result(self):
        self.write.side_effect = TimeoutError()
        self.assertEqual(await self.change(), music.PENDING)
        self.assertEqual(await self.change(), music.BLOCKED)
        self.assertEqual(self.write.await_count, 1)
        self.apply(self.bot, overwrite=acl.overwrite(), reason='late write')
        self.write.side_effect = self.apply
        await self.service.recover(self.guild)
        self.assertIsNone(store.pending_music())
        self.assertFalse(acl.individual(self.room))

    async def test_background_recovers_late_grant_without_another_put(self):
        self.write.side_effect = TimeoutError()
        self.assertEqual(await self.change(), music.PENDING)
        self.apply(self.bot, overwrite=acl.overwrite(), reason='late')
        self.write.side_effect = self.apply
        await asyncio.wait_for(self.service.cleanup, 5)
        self.assertFalse(store.pending_music())
        self.assertEqual(acl.rows(self.room), self.original)
        self.assertEqual(self.write.await_count, 2)

    async def test_expiry_survives_read_failure(self):
        self.assertEqual(await self.change(), music.GUIDE)
        self.service.live.started -= 31
        self.fetch.side_effect = TimeoutError()
        await self.service.check(self.guild, self.service.live)
        self.assertEqual(await self.change(), music.BLOCKED)
        self.assertIsNotNone(self.service.cleanup)
        self.fetch.side_effect = lambda cid: copy(self.room)
        await asyncio.wait_for(self.service.cleanup, 5)
        self.assertFalse(store.pending_music())
        self.assertEqual(acl.rows(self.room), self.original)

    async def test_storage_lock_during_revoke(self):
        self.assertEqual(await self.change(), music.GUIDE)
        with patch.object(store, 'pending_music', side_effect=sqlite3.OperationalError()):
            self.assertEqual(await self.change(42), music.PENDING)
        await asyncio.wait_for(self.service.cleanup, 5)
        self.assertEqual(acl.rows(self.room), self.original)
        self.assertFalse(store.pending_music())

    async def test_definitive_rejection(self):
        self.write.side_effect = discord.HTTPException(NS(status=400, reason='invalid'), dict(code=50035))
        self.assertEqual(await self.change(), music.BLOCKED)
        self.assertFalse(store.pending_music())
        self.write.assert_awaited_once()

    async def test_definitive_rejection_never_deletes_someone_elses_change(self):
        def reject(target, **kw):
            self.apply(target, **kw)
            raise discord.HTTPException(NS(status=400, reason='invalid'), dict(code=50035))
        self.write.side_effect = reject
        self.assertEqual(await self.change(), music.PENDING)
        await self.service.recover(self.guild)
        self.write.assert_awaited_once()
        self.assertEqual(acl.individual(self.room), (acl.ROW,))

    async def test_leave_and_return_during_grant(self):
        for who in (self.user.id, acl.JOCKIE):
            async def interrupt(target, **kw):
                self.apply(target, **kw)
                if kw['overwrite']:
                    for dest in ((None, 501) if who == self.user.id else (501, None)):
                        await self.transition(dest, who)
            self.write.side_effect = interrupt
            self.i.id += 1
            self.assertEqual(await self.change(), music.STOPPED)
            self.assertEqual(acl.rows(self.room), self.original)
            self.assertFalse(store.pending_music())

    async def test_missing_access_or_permission_clears_only_absent_row(self):
        for code in (50001, 50013):
            self.i.id += 1
            self.write.side_effect = discord.Forbidden(NS(status=403, reason='refused'), dict(code=code))
            self.assertEqual(await self.change(), music.BLOCKED)
            self.assertFalse(store.pending_music())
        self.assertEqual(self.write.await_count, 2)

    async def test_denial_despite_storage_outage_does_not_delete_foreign_grant(self):
        def reject(target, **kw):
            self.apply(target, **kw)
            raise discord.Forbidden(NS(status=403, reason='refused'), dict(code=50013))
        self.write.side_effect = reject
        with patch.object(store, 'confirm_music', side_effect=sqlite3.OperationalError()):
            self.assertEqual(await self.change(), music.PENDING)
        await self.service.recover(self.guild)
        self.assertEqual(store.music_result(501, 42), -1)
        self.write.assert_awaited_once()
        self.assertEqual(acl.individual(self.room), (acl.ROW,))

    async def test_foreign_edit_then_same_mask_is_not_ours(self):
        self.assertEqual(await self.change(), music.GUIDE)
        self.apply(self.bot, overwrite=discord.PermissionOverwrite(connect=False), reason='manual')
        self.assertEqual(await self.change(42), music.PENDING)
        self.apply(self.bot, overwrite=acl.overwrite(), reason='manual')
        await self.service.recover(self.guild)
        self.write.assert_awaited_once()
        self.apply(self.bot, overwrite=None, reason='manual')
        await self.service.recover(self.guild)
        self.assertFalse(store.pending_music())

    async def test_leave_during_initial_get(self):
        async def interrupt(cid):
            await self.transition(None, self.user.id)
            await self.transition(cid, self.user.id)
            return copy(self.room)
        self.fetch.side_effect = interrupt
        self.assertEqual(await self.change(), music.BLOCKED)
        self.write.assert_not_awaited()
        self.assertFalse(store.pending_music())

    async def test_no_duplicate_delete_after_uncertain_response(self):
        self.assertEqual(await self.change(), music.GUIDE)
        self.write.side_effect = TimeoutError()
        self.assertEqual(await self.change(42), music.PENDING)
        await self.service.recover(self.guild)
        self.assertEqual(self.write.await_count, 2)
        self.assertEqual(store.music_result(501, 42), -1)

    async def test_foreign_edit_restored_between_checks(self):
        self.assertEqual(await self.change(), music.GUIDE)
        old = copy(self.room)
        self.apply(self.bot, overwrite=discord.PermissionOverwrite(connect=False), reason='manual')
        await self.cog.on_guild_channel_update(old, self.room)
        self.apply(self.bot, overwrite=acl.overwrite(), reason='manual')
        await self.service.check(self.guild, self.service.live)
        self.write.assert_awaited_once()
        self.assertEqual(store.music_result(501, 42), -1)
        self.assertEqual(acl.individual(self.room), (acl.ROW,))

    async def test_deferred_gateway_echo_is_not_an_override(self):
        before = copy(self.room)
        self.assertEqual(await self.change(), music.GUIDE)
        await self.cog.on_guild_channel_update(before, self.room)
        await self.service.check(self.guild, self.service.live)
        self.assertIsNotNone(self.service.live)
        self.assertEqual(await self.change(42), music.STOPPED)
        self.assertEqual(acl.rows(self.room), self.original)
        self.assertIsNone(self.service.tracked)

    async def test_takeover_while_cleanup_read_is_pending(self):
        self.assertEqual(await self.change(), music.GUIDE)
        self.fetch.side_effect = TimeoutError()
        self.assertEqual(await self.change(42), music.PENDING)
        for mask in (discord.PermissionOverwrite(connect=False), acl.overwrite()):
            before = copy(self.room)
            self.apply(self.bot, overwrite=mask, reason='manual')
            await self.cog.on_guild_channel_update(before, self.room)
        self.fetch.side_effect = lambda cid: copy(self.room)
        await self.service.recover(self.guild)
        self.assertEqual(store.music_result(501, 42), -1)
        self.write.assert_awaited_once()
        self.assertEqual(acl.individual(self.room), (acl.ROW,))

    async def test_other_room_already_uses_the_instance(self):
        self.guild._update_voice_state(dict(user_id=str(acl.JOCKIE)), sdk.B.hub_id)
        self.assertEqual(await self.change(), music.BLOCKED)
        self.write.assert_not_awaited()

    async def test_role_or_room_change_during_read(self):
        def drift(cid):
            self.room.nsfw = True
            return copy(self.room)
        self.fetch.side_effect = drift
        self.assertEqual(await self.change(), music.BLOCKED)
        self.write.assert_not_awaited()

    async def test_source_drift_or_non_bot_rejected(self):
        self.i.channel=self.guild.get_channel(sdk.B.chat_id)
        self.i.channel_id=self.i.channel.id
        self.assertEqual(await self.change(),music.BLOCKED)
        self.i.channel=self.room
        self.i.channel_id=self.room.id
        self.guild.get_role(555).tags = None
        self.assertEqual(await self.change(),music.BLOCKED)
        self.write.assert_not_awaited()

    async def test_game_identity_and_no_default_editor_privilege(self):
        await self.transition(sdk.A.hub_id,7)
        await self.transition(502,7)
        self.room=self.guild.get_channel(502)
        self.i=self.click(self.room,7)
        self.i.id=77
        self.user=self.guild.get_member(7)
        self.assertEqual(central_voice.room_game(self.room),sdk.A)
        self.assertEqual(await self.change(),music.BLOCKED)
        self.write.assert_not_awaited()
        # Only a synthetic editor with all required rights can write this template.
        sdk.CentralVoiceTests.add_bot_role(self)._permissions = acl.CHANNEL
        self.assertEqual(await self.change(),music.GUIDE)
        self.assertEqual(central_voice.room_game(self.room),sdk.A)
        self.assertTrue(self.cog._room_menu_owner(self.room,7))
        self.assertFalse(self.room.permissions_for(self.guild.get_member(8)).connect)
        self.user._roles.remove(sdk.A.role_id)
        await self.service.check(self.guild,self.service.live)
        self.assertFalse(acl.individual(self.room))
        self.assertIsNone(store.pending_music())


class MediaRemovalTests(unittest.IsolatedAsyncioTestCase):
    setUp = sdk.CentralVoiceTests.setUp
    add_bot_role = sdk.CentralVoiceTests.add_bot_role
    install_profile = sdk.CentralVoiceTests.install_profile

    async def test_exact_approved_deltas_and_rollback(self):
        from features import hub_profiles as profiles
        # Synthetic managed roles on the original four media shapes, no
        # assumptions about current app identities or live approval.
        roles = [rid for rid, (a, d) in profiles._SHARED.items()
                 if not d and not a & ~profiles._MEDIA][-4:]
        for n, rid in enumerate(roles):
            self.add_bot_role(rid, bot_id=800+n, held=False)
        for slug in ('gta', 'fc', '2k', 'apex', 'bf', 'df', 'hd2', 'mh', 'tfd', 'wwm'):
            game, hub, chat, original = self.install_profile(slug)
            with self.subTest(game=slug), patch.object(profiles, 'REVIEWED_MEDIA_REMOVALS', {}) as allowed:
                changed = original
                for n, rid in enumerate(roles):
                    changed = [r for r in changed if r['id'] != rid]
                    hub._fill_overwrites(dict(permission_overwrites=changed))
                    self.assertIsNone(central_voice.hub_game(hub))
                    allowed[hub.id, rid] = 999
                    self.assertIsNone(central_voice.hub_game(hub))
                    allowed[hub.id, rid] = 800+n
                    self.assertEqual(central_voice.entry_game(hub, self.user), game)
                    self.assertEqual(central_voice.entry_game(chat, self.user), game)
                    self.assertFalse(hub.permissions_for(self.guild.get_member(8)).view_channel)
                    for bad in [sdk.grant(rid, connect=True), sdk.grant(rid, embed_links=False), changed[0]]:
                        hub._fill_overwrites(dict(permission_overwrites=changed+[bad]))
                        self.assertIsNone(central_voice.hub_game(hub))
                hub._fill_overwrites(dict(permission_overwrites=original))
                self.assertEqual(central_voice.hub_game(hub), game)
                self.user._roles.remove(game.role_id)


class AuditedHubTests(unittest.IsolatedAsyncioTestCase):
    setUp = sdk.CentralVoiceTests.setUp
    add_bot_role = sdk.CentralVoiceTests.add_bot_role
    install_profile = sdk.CentralVoiceTests.install_profile
    create_payload = sdk.CentralVoiceTests.create_payload
    join = sdk.CentralVoiceTests.join

    apps = {
        1400830567653576717: 491614535812120596,
        1363086816827281569: 268478587651358721,
        1279370342871339011: 1104973139257081909,
        1299646320860200965: 1041679706988228639,
    }
    games = ('gta', 'fc', '2k', 'apex', 'bf', 'df', 'hd2', 'mh', 'tfd', 'wwm')

    async def test_original_partial_clean_and_restored_hubs(self):
        from features.hub_profiles import REVIEWED_MEDIA_REMOVALS
        for rid, app in self.apps.items():
            self.add_bot_role(rid, bot_id=app, held=False)
        expected = {}
        for slug in self.games:
            game, hub, chat, original = self.install_profile(slug)
            expected.update({(hub.id, rid): app for rid, app in self.apps.items()})
            for mask in [*range(16), 0]:
                with self.subTest(slug=slug, mask=mask):
                    omit = {rid for i, rid in enumerate(self.apps) if mask & (1 << i)}
                    rows = [r for r in original if r['id'] not in omit]
                    hub._fill_overwrites(dict(permission_overwrites=rows[::-1]))
                    self.assertEqual(central_voice.entry_game(hub, self.user), game)
                    self.assertEqual(central_voice.entry_game(chat, self.user), game)
                    self.assertIsNone(central_voice.entry_game(hub, self.guild.get_member(8)))
                    self.assertFalse(hub.permissions_for(self.guild.get_member(8)).view_channel)
            self.user._roles.remove(game.role_id)
        self.assertEqual(REVIEWED_MEDIA_REMOVALS, expected)

    async def test_clean_voice_event_moves_owner_and_fails_closed_on_drift(self):
        for rid, app in self.apps.items():
            self.add_bot_role(rid, bot_id=app, held=False)
        game, hub, _, original = self.install_profile('gta')
        rows = [r for r in original if r['id'] not in self.apps]
        for rid in self.apps:
            role = self.guild.get_role(rid)
            hub._fill_overwrites(dict(permission_overwrites=rows))
            with patch.object(role.tags, 'bot_id', 42):
                self.assertIsNone(central_voice.hub_game(hub))
            with patch.object(role, 'managed', False):
                self.assertIsNone(central_voice.hub_game(hub))
            with patch.object(role, '_permissions', discord.Permissions(administrator=True).value):
                self.assertIsNone(central_voice.hub_game(hub))
            for changed in (sdk.grant(rid, embed_links=False), sdk.grant(rid, connect=True)):
                hub._fill_overwrites(dict(permission_overwrites=rows+[changed]))
                self.assertIsNone(central_voice.hub_game(hub))
        for row in rows:
            hub._fill_overwrites(dict(permission_overwrites=[r for r in rows if r is not row]))
            self.assertIsNone(central_voice.hub_game(hub))
        hub._fill_overwrites(dict(permission_overwrites=rows))
        await self.join(game)
        self.create.assert_awaited_once()
        room = self.guild.get_channel(501)
        self.assertEqual(self.move.await_args.args, (room,))
        self.assertEqual(central_voice.room_game(room), game)
        self.assertTrue(room.permissions_for(self.user).connect)
        self.assertFalse(room.permissions_for(self.guild.get_member(8)).connect)
