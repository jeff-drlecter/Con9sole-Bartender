"""Synthetic room ownership, persistent naming and real recruitment callback tests."""
import asyncio
import json
import tempfile
import types
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import discord

from cogs.squad_cards import CardView, Details, GamePicker, ModePicker, RecruitmentChoices, SquadCards, sync_mode_name
from cogs.tempvc import TempVC
from core.action_guard import shared_async_lock
from features import tempvc_storage


class _RoomFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        for target, value in [('features.tempvc_storage.STATS_DB', Path(self.temp.name) / 'stats.sqlite3'),
                              ('config.GUILD_ID', 1), ('cogs.tempvc.MODE_NAME_DEBOUNCE_SECONDS', 0),
                              ('cogs.tempvc.VC_LIMIT_CHANNEL_COOLDOWNS', {})]:
            self.enterContext(patch(target, value))
        self.enterContext(patch('cogs.tempvc.get_vc_limit_channel_cooldown_seconds', return_value=0))
        self.enterContext(patch('cogs.tempvc.is_temp_vc_id', return_value=True))
        self.enterContext(patch('utils.is_temp_vc_id', return_value=True))
        tempvc_storage.init_tempvc_db()
        tempvc_storage.remember(42, 1, 5)
        self.channel = MagicMock(spec=discord.VoiceChannel)
        self.channel.id, self.channel.name = 42, '原有完整房名'
        self.channel.guild.id = 1
        self.channel.guild.voice_channels = [self.channel]
        self.channel.guild.get_channel.return_value = self.channel
        self.channel.guild.fetch_channel = AsyncMock(return_value=self.channel)
        async def edit(**kwargs):
            self.channel.name = kwargs['name']
            return self.channel
        self.channel.edit = AsyncMock(side_effect=edit)
        self.bot = MagicMock()
        self.bot.guilds = [self.channel.guild]
        self.bot.wait_until_ready = AsyncMock()
        self.cog = TempVC(self.bot)

    async def asyncTearDown(self):
        await self.cog.cog_unload()

    async def drain(self):
        if hasattr(self, 'squad'):
            self.squad._community_retry_after = {}
            await self.squad.retry_community_names()
        await asyncio.wait_for(asyncio.gather(*self.cog._mode_tasks.values()), timeout=2)

    async def select(self, name, *, source='session:s', owner=5, mode=''):
        return await self.cog.set_community_name(self.channel, name, owner_id=owner, source=source, mode=mode)


class CommunityRoomTests(_RoomFixture):
    async def test_repeated_accepted_name_never_rewrites_or_reschedules_rest(self):
        with patch.object(tempvc_storage, 'set_community_name', wraps=tempvc_storage.set_community_name) as write:
            self.assertTrue(await self.select('同一公會'))
            self.assertTrue(await self.select('同一公會'))
            await self.drain()
            self.assertTrue(await self.select('同一公會'))
            write.assert_called_once()
        self.channel.guild.fetch_channel.assert_awaited_once()
        self.channel.edit.assert_awaited_once()
        self.assertFalse(self.cog._mode_tasks)

    async def test_full_name_replacement_modes_and_clear_preserve_original(self):
        self.assertTrue(await self.select('一個完整公會名稱'))
        self.cog.queue_mode_name(self.channel, 'REC')
        await self.drain()
        self.assertEqual(self.channel.name, '一個完整公會名稱')
        self.assertTrue(await self.select('第二個公會'))
        await self.drain()
        self.cog.queue_mode_name(self.channel, 'Park')
        self.assertFalse(self.cog._mode_tasks)
        self.assertTrue(await self.select(None))
        await self.drain()
        self.assertEqual(self.channel.name, '原有完整房名')
        self.assertEqual(tempvc_storage.community_names(1), {})

    async def test_source_handover_and_stale_clear_cannot_replace_new_round(self):
        await self.select('第一個公會')
        await self.select('下一局公會', source='plan:next')
        self.assertTrue(await self.select(None))
        await self.drain()
        self.assertEqual(self.channel.name, '下一局公會')
        self.assertEqual(tempvc_storage.community_names(1)[42]['source'], 'plan:next')
        await self.select(None, source='plan:next')
        await self.drain()
        self.assertEqual(self.channel.name, '原有完整房名')

    async def test_pending_mode_cannot_overwrite_selected_community(self):
        self.channel.name = '小隊call • 1'
        self.cog.queue_mode_name(self.channel, 'REC')
        await self.select('完整公會名')
        await self.drain()
        self.assertEqual(self.channel.name, '完整公會名')
        self.assertEqual(self.channel.edit.await_count, 1)

    async def test_current_owner_tracking_guild_and_pending_owner_change(self):
        self.assertFalse(await self.select('不能改', owner=6))
        with patch('cogs.tempvc.is_temp_vc_id', return_value=False):
            self.assertFalse(await self.select('不能改'))
        self.channel.guild.id = 2
        self.assertFalse(await self.select('不能改'))
        self.channel.guild.id = 1
        await self.select('稍後不能改')
        tempvc_storage.remember(42, 1, 6)
        await self.drain()
        self.channel.edit.assert_not_awaited()

    async def test_busy_worker_does_not_wait_with_stale_caller_authorization(self):
        async with shared_async_lock('tempvc-name', 42):
            self.assertFalse(await asyncio.wait_for(self.select('不能排隊'), timeout=0.1))
        self.assertEqual(tempvc_storage.community_names(1), {})

    async def test_restart_resumes_intent_and_clear(self):
        await self.select('Entry Level', mode='Clubs 球會')
        await self.cog.cog_unload()
        self.cog = TempVC(self.bot)
        with patch('cogs.tempvc.bootstrap_track_temp_vcs', AsyncMock(return_value=[42])), \
                patch('cogs.tempvc.schedule_delete_if_empty', AsyncMock()), \
                patch('cogs.tempvc.get_sweep_interval_seconds', return_value=0):
            await self.cog.cog_load()
            await self.cog._startup_task
            await self.drain()
        self.assertEqual(self.channel.name, 'Clubs 球會．Entry Level')
        await self.select(None)
        await self.drain()
        self.assertEqual(self.channel.name, '原有完整房名')

    async def test_http_failure_retries_latest_intent_without_new_room(self):
        response = types.SimpleNamespace(status=503, reason='synthetic')
        original = self.channel.edit.side_effect
        async def edit(**kwargs):
            self.channel.edit.side_effect = original
            raise discord.HTTPException(response, 'synthetic')
        self.channel.edit.side_effect = edit
        await self.select('重試公會')
        await self.drain()
        self.assertEqual(self.channel.name, '重試公會')
        self.assertEqual(self.channel.edit.await_count, 2)

    async def test_reserved_hub_name_is_disambiguated(self):
        with patch('config.TEMP_VC_HUB_NAME', '開房入口', create=True):
            await self.select('開房入口')
            await self.drain()
        self.assertEqual(self.channel.name, '公會 · 開房入口')

    async def test_forget_removes_naming_state_and_unselected_mode_uses_no_db(self):
        await self.select('公會')
        await self.drain()
        tempvc_storage.forget(42)
        self.assertEqual(tempvc_storage.community_names(1), {})
        self.cog._community_names.clear()
        self.channel.name = '小隊call • 1'
        with patch('features.tempvc_storage.creator_id', side_effect=AssertionError('unexpected DB lookup')):
            self.cog.queue_mode_name(self.channel, 'REC')
            await self.drain()
        self.assertEqual(self.channel.name, 'REC • 1')


class _RecruitmentFixture(_RoomFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.member = MagicMock(spec=discord.Member)
        self.member.id, self.member.bot = 5, False
        self.member.guild_permissions = discord.Permissions.none()
        self.member.roles = []
        self.member.voice.channel = self.channel
        self.channel.members = [self.member]
        self.channel.permissions_for.return_value = types.SimpleNamespace(view_channel=True, connect=True)
        self.channel.guild.fetch_member = AsyncMock(return_value=self.member)
        self.channel.guild.fetch_roles = AsyncMock(return_value=[])
        self.channel.category = None
        self.directory = types.SimpleNamespace(directory=types.SimpleNamespace(get=Mock(return_value={
            'key': 'team', 'name': '合成公會', 'game': 'FC', 'archived': False,
            'pic_id': 99, 'notes': '不可在召集卡顯示', 'status': 'open'})))
        self.bot.get_cog.side_effect = lambda name: {'TempVC': self.cog, 'CommunityDirectory': self.directory}.get(name)
        self.bot.get_channel.side_effect = lambda cid: self.channel if cid == 42 else self.destination
        self.destination = MagicMock(spec=discord.TextChannel)
        self.destination.id, self.destination.guild = 30, self.channel.guild
        self.destination.permissions_for.return_value = types.SimpleNamespace(view_channel=True, read_message_history=True)
        self.destination.fetch_message = AsyncMock(return_value=types.SimpleNamespace(id=99, author=self.bot.user))
        self.channel.guild.fetch_channel.side_effect = lambda cid: self.channel if cid == 42 else self.destination
        self.session = dict(id='s', started=1, game='EA SPORTS FC', mode='', destination=30, message=99, participants={})
        self.squad = SquadCards.__new__(SquadCards)
        self.squad.bot, self.squad.state, self.squad.lock = self.bot, {'sessions': {'42': self.session}}, asyncio.Lock()
        self.squad.save, self.squad.render = Mock(), AsyncMock()
        self.squad.notify_interested = AsyncMock()
        self.enterContext(patch('cogs.tempvc.user_can_admin_teardown', return_value=False))

    def interaction(self):
        response = types.SimpleNamespace(is_done=Mock(return_value=False), send_message=AsyncMock())
        async def defer(**kwargs):
            response.is_done.return_value = True
        response.defer = AsyncMock(side_effect=defer)
        message = types.SimpleNamespace(id=501, flags=types.SimpleNamespace(ephemeral=True),
            interaction_metadata=types.SimpleNamespace(user=self.member))
        return types.SimpleNamespace(guild_id=1, channel_id=30, guild=self.channel.guild, user=self.member,
            type=discord.InteractionType.component, message=message, response=response,
            followup=types.SimpleNamespace(send=AsyncMock()), edit_original_response=AsyncMock())

    async def callback(self):
        interaction = self.interaction()
        with patch('features.squad_community.choose_community', AsyncMock()) as chooser:
            choices = RecruitmentChoices(self.squad, '42', self.session)
            button = next(child for child in choices.children if getattr(child, 'label', None) == '公會（選填／清除）')
            await button.callback(interaction)
            chooser.assert_awaited_once()
            interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            return chooser.call_args.args[2]


class RecruitmentCommunityTests(_RecruitmentFixture):
    async def test_old_selection_checks_live_session_and_directory_again_under_lock(self):
        callback = await self.callback()
        self.directory.directory.get.return_value['game'] = 'Monster Hunter'
        await callback(self.interaction(), 'team')
        self.session['game'] = 'Monster Hunter'
        await callback(self.interaction(), 'team')
        self.assertNotIn('community_key', self.session)
        self.squad.save.assert_not_called()
        self.squad.render.assert_not_awaited()
        self.squad.notify_interested.assert_not_awaited()

    async def test_normal_entry_select_replace_clear_and_mode_bridge(self):
        callback = await self.callback()
        await callback(self.interaction(), 'team')
        self.assertEqual(self.session['community_key'], 'team')
        self.assertEqual(self.session['community_owner'], 5)
        self.squad.render.assert_awaited_once()
        sync_mode_name(self.squad, self.channel, dict(self.session, mode='REC'))
        await self.drain()
        self.assertEqual(self.channel.name, '合成公會')
        callback = await self.callback()
        await callback(self.interaction(), None)
        await self.drain()
        self.assertIsNone(self.session['community_key'])
        self.assertEqual(self.channel.name, '原有完整房名')

    async def test_selection_rechecks_old_session_source_room_owner_and_archived(self):
        callback = await self.callback()
        for change in ('session', 'ended', 'channel', 'room', 'owner', 'plan', 'archived'):
            with self.subTest(change=change):
                self.squad.state['sessions']['42'] = self.session
                self.session.pop('ended', None)
                self.session.pop('plan_id', None)
                self.member.voice.channel = self.channel
                tempvc_storage.remember(42, 1, 5)
                self.directory.directory.get.return_value['archived'] = False
                i = self.interaction()
                if change == 'session': self.squad.state['sessions']['42'] = dict(self.session)
                if change == 'ended': self.session['ended'] = 10
                if change == 'channel': i.channel_id = 31
                if change == 'room': self.member.voice.channel = types.SimpleNamespace(id=43)
                if change == 'owner': tempvc_storage.remember(42, 1, 6)
                if change == 'plan': self.session['plan_id'] = 'plan'
                if change == 'archived': self.directory.directory.get.return_value['archived'] = True
                await callback(i, 'team')
                i.followup.send.assert_awaited_once()
                self.assertNotIn('community_key', self.session)
                self.squad.save.assert_not_called()
                self.assertEqual(tempvc_storage.community_names(1), {})

    async def test_directory_changes_while_loading_existing_message_or_reserving_replacement(self):
        self.session['community_key'] = 'team'
        message = types.SimpleNamespace(id=99, author=self.bot.user, content='', edit=AsyncMock())

        async def fetch(_):
            self.directory.directory.get.return_value['game'] = 'TFT'
            return message

        async def reserve(operation, *args, **kwargs):
            if operation.__name__ == 'begin_card_post':
                self.directory.directory.get.return_value['game'] = 'TFT'
                return 123

        self.destination.fetch_message.side_effect = fetch
        self.destination.send = AsyncMock(return_value=message)
        with patch('cogs.squad_cards.interest_topic', return_value=None), patch('cogs.squad_cards.run_stats', reserve):
            for action in (message.edit, self.destination.send):
                self.directory.directory.get.return_value['game'] = 'FC'
                if action is self.destination.send:
                    self.destination.fetch_message.side_effect = discord.NotFound(types.SimpleNamespace(
                        status=404, reason='Missing'), 'Missing')
                await SquadCards.render(self.squad, self.channel, self.session)
                action.assert_awaited_once()
                kwargs = action.await_args.kwargs
                self.assertNotIn('公會', [f.name for f in kwargs['embed'].fields])
                self.assertNotIn('squad-community:s', [c.custom_id for c in kwargs['view'].children])
                self.assertEqual(kwargs['allowed_mentions'].to_dict(), {'parse': []})

    async def test_replacement_does_not_inherit_stale_community_alongside_rank(self):
        from features.recruit_rank import declaration
        from features.voice_rank import FIELD
        self.session.update(game='聯盟戰棋 TFT', mode='積分對戰', recruit_rank=declaration('solo', '銀牌'),
                            community_key='team')
        card = self.directory.directory.get.return_value
        card['game'] = 'TFT'

        async def removed(**kwargs):
            self.assertEqual([f.name for f in kwargs['embed'].fields], [FIELD, '公會'])
            card['game'] = replacement
            raise discord.NotFound(types.SimpleNamespace(status=404, reason='Gone'), 'Gone')

        self.destination.fetch_message.return_value = types.SimpleNamespace(id=99, content='', edit=removed)
        self.destination.send = AsyncMock(return_value=types.SimpleNamespace(id=101))
        for replacement in ('FC', 'TFT'):
            card['game'] = 'TFT'
            self.session['message'] = 99
            self.destination.send.reset_mock()
            with patch('cogs.squad_cards.interest_topic', return_value=None), \
                    patch('cogs.squad_cards.run_stats', AsyncMock(return_value=None)):
                await SquadCards.render(self.squad, self.channel, self.session)
            self.destination.send.assert_awaited_once()
            kwargs = self.destination.send.await_args.kwargs
            fields = [FIELD, '公會'] if replacement == 'TFT' else [FIELD]
            self.assertEqual([f.name for f in kwargs['embed'].fields], fields)
            self.assertEqual('squad-community:s' in [c.custom_id for c in kwargs['view'].children], replacement == 'TFT')
            self.assertEqual(kwargs['allowed_mentions'].to_dict(), {'parse': []})

    async def test_public_card_only_name_private_button_and_no_footprint_metadata(self):
        callback = await self.callback()
        await callback(self.interaction(), 'team')
        await self.drain()
        message = types.SimpleNamespace(id=99, author=self.bot.user, content='', edit=AsyncMock())
        self.destination.fetch_message.return_value = message
        with patch('cogs.squad_cards.interest_topic', return_value=None), \
                patch('cogs.squad_cards.run_stats', AsyncMock(return_value=None)):
            await SquadCards.render(self.squad, self.channel, self.session)
            kwargs = message.edit.call_args.kwargs
            self.assertEqual([(f.name, f.value) for f in kwargs['embed'].fields], [('公會', '合成公會')])
            self.assertIn('squad-community:s', [c.custom_id for c in kwargs['view'].children])
            self.assertEqual(kwargs['allowed_mentions'].to_dict(), discord.AllowedMentions.none().to_dict())
            self.directory.directory.get.return_value['game'] = 'TFT'
            await SquadCards.render(self.squad, self.channel, self.session)
            kwargs = message.edit.await_args.kwargs
            self.assertNotIn('公會', [f.name for f in kwargs['embed'].fields])
            self.assertNotIn('squad-community:s', [c.custom_id for c in kwargs['view'].children])
            self.assertEqual(self.session['community_key'], 'team')
            self.squad.finish_footprint = AsyncMock()
            self.session['ended'] = 100
            await SquadCards.render(self.squad, self.channel, self.session, ended=True)
            args = self.squad.finish_footprint.call_args.args
            self.assertNotIn('公會', [f.name for f in args[3].fields])
            self.assertNotIn('squad-community:s', [c.custom_id for c in args[4].children])
        await self.drain()
        self.assertEqual(self.channel.name, '原有完整房名')

    async def test_older_picker_cannot_undo_new_selection_or_updated_public_source(self):
        old = await self.callback()
        current = await self.callback()
        await current(self.interaction(), 'team')
        await old(self.interaction(), None)
        self.assertEqual(self.session['community_key'], 'team')
        newer = await self.callback()
        self.session['message'] = 100
        await newer(self.interaction(), None)
        self.assertEqual(self.session['community_key'], 'team')
        await self.drain()

    async def test_missing_or_inaccessible_source_never_changes_room(self):
        callback = await self.callback()
        self.destination.fetch_message.side_effect = discord.NotFound(types.SimpleNamespace(status=404, reason='synthetic'), 'gone')
        await callback(self.interaction(), 'team')
        self.destination.fetch_message.side_effect = None
        self.destination.permissions_for.return_value.view_channel = False
        await callback(self.interaction(), 'team')
        self.squad.save.assert_not_called()
        self.assertEqual(tempvc_storage.community_names(1), {})

    async def test_persist_before_queue_failure_and_retry_without_unauthorized_rename(self):
        callback = await self.callback()
        self.squad.save.side_effect = OSError('synthetic')
        with patch.object(self.cog, 'set_community_name', AsyncMock()) as rename:
            await callback(self.interaction(), 'team')
            rename.assert_not_awaited()
        self.assertNotIn('community_key', self.session)
        self.squad.save.side_effect = None
        with patch.object(self.cog, 'set_community_name', AsyncMock(return_value=False)):
            await callback(self.interaction(), 'team')
        self.assertEqual(self.session['community_key'], 'team')
        self.assertTrue(self.session['dirty'])
        self.assertEqual(tempvc_storage.community_names(1), {})
        self.assertTrue(await self.squad.sync_community_room(self.channel, self.session))
        await self.drain()
        self.assertEqual(self.channel.name, '合成公會')

    async def test_unreadable_directory_keeps_existing_name_and_intent(self):
        from features.community_directory import DirectoryUnavailable
        callback = await self.callback()
        await callback(self.interaction(), 'team')
        await self.drain()
        self.directory.directory.get.side_effect = DirectoryUnavailable()
        await self.squad.sync_community_room(self.channel, self.session)
        await self.squad.retry_community_names()
        self.assertIn('session:s', self.squad.state['community_name_updates'])
        self.assertEqual(self.channel.name, '合成公會')
        self.assertEqual(tempvc_storage.community_names(1)[42]['community_name'], '合成公會')

    async def test_room_controller_uses_real_owner_and_rechecks_revoked_control(self):
        self.member.id = 6
        with patch('cogs.tempvc.user_can_admin_teardown', return_value=True):
            callback = await self.callback()
            await callback(self.interaction(), 'team')
        self.assertEqual(self.session['community_owner'], 5)
        with patch('cogs.tempvc.user_can_admin_teardown', return_value=True):
            stale = await self.callback()
        await stale(self.interaction(), None)
        self.assertEqual(self.session['community_key'], 'team')
        await self.drain()

    async def test_staff_from_original_card_outside_room_select_replace_clear(self):
        for staff_role in ('Helper', 'Admin'):
            with self.subTest(staff=staff_role):
                self.member.id, self.member.voice = 6, None
                self.member.roles = [types.SimpleNamespace(id=8, name='helpers')] if staff_role == 'Helper' else []
                self.member.guild_permissions = discord.Permissions(administrator=staff_role == 'Admin')
                original = self.interaction()
                original.message.id, original.message.flags.ephemeral = 99, False
                original.response.send_message = AsyncMock()
                with patch('cogs.squad_cards.interest_topic', return_value=None):
                    view = CardView(self.squad, '42', self.session)
                button = next(c for c in view.children if c.custom_id == 'squad:s')
                await button.callback(original)
                choices = original.response.send_message.call_args.kwargs['view']
                with patch('features.squad_community.choose_community', AsyncMock()) as chooser:
                    await next(c for c in choices.children if getattr(c, 'label', None) == '公會（選填／清除）').callback(self.interaction())
                    await chooser.call_args.args[2](self.interaction(), 'team')
                await self.drain()
                self.assertEqual(self.channel.name, '合成公會')
                self.assertEqual(self.session['community_owner'], 5)
                self.directory.directory.get.return_value['name'] = '另一公會'
                callback = await self.callback()
                await callback(self.interaction(), 'another')
                await self.drain()
                self.assertEqual(self.channel.name, '另一公會')
                callback = await self.callback()
                await callback(self.interaction(), None)
                await self.drain()
                self.assertEqual(self.channel.name, '原有完整房名')
                self.directory.directory.get.return_value['name'] = '合成公會'

    async def test_staff_picker_rechecks_fetched_roles_visibility_and_source(self):
        self.member.id, self.member.voice = 6, None
        self.member.roles = [types.SimpleNamespace(id=8, name='helpers')]
        callback = await self.callback()
        revoked = MagicMock(spec=discord.Member)
        revoked.id, revoked.bot, revoked.voice = 6, False, None
        revoked.roles, revoked.guild_permissions = [], discord.Permissions.none()
        self.channel.guild.fetch_member.return_value = revoked
        await callback(self.interaction(), 'team')  # Cached click still says Helper.
        self.squad.save.assert_not_called()
        self.channel.guild.fetch_member.return_value = self.member
        for permission, field in ((self.channel.permissions_for.return_value, 'connect'),
                                  (self.channel.permissions_for.return_value, 'view_channel'),
                                  (self.destination.permissions_for.return_value, 'read_message_history')):
            setattr(permission, field, False)
            await callback(self.interaction(), 'team')
            self.squad.save.assert_not_called()
            setattr(permission, field, True)
        self.session['message'] = 100
        await callback(self.interaction(), 'team')
        self.squad.save.assert_not_called()

    async def test_room_control_without_staff_cannot_assist_outside_room(self):
        self.member.id, self.member.voice = 6, None
        with patch('cogs.tempvc.user_can_admin_teardown', return_value=True), \
                patch('features.squad_community.choose_community', AsyncMock()) as chooser:
            await RecruitmentChoices(self.squad, '42', self.session).community(self.interaction())
            chooser.assert_not_awaited()

    async def test_staff_cannot_relabel_wrong_guild_or_non_voice_fetch(self):
        self.member.id, self.member.voice = 6, None
        self.member.roles = [types.SimpleNamespace(id=8, name='helpers')]
        callback = await self.callback()
        for kind, guild_id in ((discord.VoiceChannel, 2), (discord.TextChannel, 1)):
            channel = MagicMock(spec=kind)
            channel.id, channel.guild.id = 42, guild_id
            self.channel.guild.fetch_channel.side_effect = lambda cid: channel if cid == 42 else self.destination
            await callback(self.interaction(), 'team')
            self.squad.save.assert_not_called()
        self.channel.guild.fetch_channel.side_effect = OSError('unavailable')
        await callback(self.interaction(), 'team')
        self.squad.save.assert_not_called()

    async def test_new_plan_binding_rejects_picker_before_session_render(self):
        from features.squad_plans import PlanBook
        callback = await self.callback()
        book = PlanBook(Path(self.temp.name) / 'plans.json', clock=lambda: 1000)
        plan = book.create(guild=1, channel=30, owner=5, game='合成遊戲', mode='', start=1100, party=1, capacity=3)
        book.publish(plan['id'], 99)
        book.link_voice(plan['id'], 5, 42)
        previous = self.bot.get_cog.side_effect
        self.bot.get_cog.side_effect = lambda name: types.SimpleNamespace(book=book) if name == 'SquadPlans' else previous(name)
        await callback(self.interaction(), 'team')
        self.squad.save.assert_not_called()
        self.assertNotIn('community_key', self.session)
        self.assertEqual(tempvc_storage.community_names(1), {})

    async def test_mode_edits_keep_community_and_cross_game_change_requires_removal(self):
        self.member.id = 6  # An ordinary participant may edit mode, but cannot choose the community.
        self.session.update(community_key='team', community_owner=5, profile='fc')
        self.directory.directory.get.return_value['name'] = 'Entry Level'
        self.squad.render = types.MethodType(SquadCards.render, self.squad)
        message = types.SimpleNamespace(id=99, author=self.bot.user, content='', edit=AsyncMock())
        self.destination.fetch_message.return_value = message
        with patch('cogs.squad_cards.interest_topic', return_value=None), \
                patch('cogs.squad_cards.run_stats', AsyncMock(return_value=None)):
            picker = ModePicker(self.squad, '42', self.session, 'fc')
            picker._values = ['Clubs 球會']
            await picker.callback(self.interaction())
            await self.drain()
            self.assertEqual(self.channel.name, 'Clubs 球會．Entry Level')
            self.assertEqual(self.session['community_owner'], 5)
            self.assertEqual(self.session['community_key'], 'team')
            custom = Details(self.squad, '42', self.session)
            custom.game._value, custom.mode._value, custom.missing._value = 'FC27', ' 自訂 模式． ', '2'
            await custom.on_submit(self.interaction())
            await self.drain()
            self.assertEqual(self.channel.name, '自訂 模式．Entry Level')
            # The custom game changed: reopen settings instead of reusing a stale selector.
            picker = ModePicker(self.squad, '42', self.session, 'fc')
            picker._values = ['__none__']
            await picker.callback(self.interaction())
            await self.drain()
            self.assertEqual(self.channel.name, 'Entry Level')
            picker._values = ['Clubs 球會']
            await picker.callback(self.interaction())
            await self.drain()
            previous = dict(self.session)
            custom = Details(self.squad, '42', self.session)
            custom.game._value = 'Monster Hunter'
            denied = self.interaction()
            await custom.on_submit(denied)
            self.assertIn('移除公會', denied.followup.send.await_args.args[0])
            self.assertEqual(self.session, previous)
            game = GamePicker(self.squad, '42', self.session, 'fc')
            game._values = ['other']
            denied = self.interaction()
            await game.callback(denied)
            await self.drain()
            self.assertIn('移除公會', denied.followup.send.await_args.args[0])
            self.assertEqual(self.session, previous)
            self.assertEqual(self.channel.name, 'Clubs 球會．Entry Level')
            self.assertEqual(self.session['community_key'], 'team')

    async def test_mode_retry_uses_persisted_latest_mode_and_never_takes_new_plan_source(self):
        self.session.update(community_key='team', community_owner=5, mode='Clubs 球會')
        self.directory.directory.get.return_value['name'] = 'Entry Level'
        await self.squad.sync_community_room(self.channel, self.session)
        with patch.object(self.cog, 'set_community_name', AsyncMock(return_value=False)):
            await self.squad.retry_community_names()
        self.session['mode'] = 'REC'
        await self.squad.sync_community_room(self.channel, self.session)
        restarted = SquadCards.__new__(SquadCards)
        restarted.bot, restarted.state = self.bot, json.loads(json.dumps(self.squad.state))
        restarted.save = Mock()
        await restarted.retry_community_names()
        await asyncio.gather(*self.cog._mode_tasks.values())
        self.assertEqual(self.channel.name, 'REC．Entry Level')
        self.session['mode'] = '其他模式'
        await self.squad.sync_community_room(self.channel, self.session)
        from features.squad_plans import PlanBook
        book = PlanBook(Path(self.temp.name) / 'new-plan.json', clock=lambda: 1000)
        plan = book.create(guild=1, channel=30, owner=5, game='合成遊戲', mode='REC', start=1100, party=1, capacity=3)
        book.publish(plan['id'], 100)
        book.link_voice(plan['id'], 5, 42)
        previous = self.bot.get_cog.side_effect
        self.bot.get_cog.side_effect = lambda name: types.SimpleNamespace(book=book) if name == 'SquadPlans' else previous(name)
        await self.select('新場次公會', source=f"plan:{plan['id']}", mode='REC')
        await asyncio.gather(*self.cog._mode_tasks.values())
        self.squad._community_retry_after = {}
        await self.squad.retry_community_names()
        self.assertEqual(self.channel.name, 'REC．新場次公會')
        self.assertFalse(self.squad.state['community_name_updates'])

    async def test_optional_faults_do_not_gate_card_notices_or_refresh_on_recovery(self):
        from features.community_directory import DirectoryUnavailable
        self.session.update(community_key='team', community_owner=5)
        message = types.SimpleNamespace(id=99, author=self.bot.user, content='', edit=AsyncMock())
        self.destination.fetch_message.return_value = message
        original_get_cog = self.bot.get_cog.side_effect
        for fault in ('directory', 'missing_tempvc', 'busy'):
            with self.subTest(fault=fault), ExitStack() as stack:
                stack.enter_context(patch('cogs.squad_cards.interest_topic', return_value=None))
                stack.enter_context(patch('cogs.squad_cards.run_stats', AsyncMock(return_value=None)))
                with ExitStack() as faults:
                    if fault == 'directory':
                        faults.enter_context(patch.object(self.directory.directory, 'get', side_effect=DirectoryUnavailable()))
                    elif fault == 'missing_tempvc':
                        faults.enter_context(patch.object(self.bot, 'get_cog', side_effect=lambda name: None if name == 'TempVC' else original_get_cog(name)))
                    else:
                        faults.enter_context(patch.object(self.cog, 'set_community_name', AsyncMock(return_value=False)))
                    before_notices = self.squad.notify_interested.await_count
                    before_edits = message.edit.await_count
                    original_name = self.channel.name
                    await SquadCards.render(self.squad, self.channel, self.session)
                    self.assertEqual(message.edit.await_count, before_edits + 1)
                    self.assertEqual(self.squad.notify_interested.await_count, before_notices + 1)
                    self.squad._community_retry_after = {}
                    await self.squad.retry_community_names()
                    self.assertIn('session:s', self.squad.state['community_name_updates'])
                    self.assertEqual(self.channel.name, original_name)
                    # Retry backoff prevents repeated optional lookups on the next tick.
                    with patch.object(tempvc_storage, 'creator_id', side_effect=AssertionError('retry too soon')):
                        await self.squad.retry_community_names()
                await self.drain()
                self.assertEqual(self.channel.name, '合成公會')
                self.assertFalse(self.squad.state['community_name_updates'])
                self.assertEqual(message.edit.await_count, before_edits + 1)
                self.assertEqual(self.squad.notify_interested.await_count, before_notices + 1)
                self.squad.render.assert_not_awaited()
        with patch.object(tempvc_storage, 'creator_id', side_effect=AssertionError('idle lookup')):
            await self.squad.retry_community_names()

    async def test_end_footprint_and_notice_close_finish_while_cleanup_survives_restart(self):
        self.session.update(community_key='team', community_owner=5)
        await self.select('合成公會')
        await self.drain()
        self.squad.path = str(Path(self.temp.name) / 'sessions.json')
        self.squad.save = types.MethodType(SquadCards.save, self.squad)
        self.squad.state['settings'] = {'routes': {'20': 30}}
        self.session.update(ended=100, participants={'5': '合成玩家'})
        self.channel.category_id, self.channel.members = 20, []
        self.channel.guild.afk_channel = None
        self.bot.get_guild.return_value = self.channel.guild
        self.bot.is_ready.return_value = True
        self.squad.render = types.MethodType(SquadCards.render, self.squad)
        self.squad.finish_footprint, self.squad.close_finished_notices = AsyncMock(), AsyncMock()
        message = types.SimpleNamespace(id=99, author=self.bot.user, content='', edit=AsyncMock())
        self.destination.fetch_message.return_value = message
        with patch('cogs.squad_cards.interest_topic', return_value=None), \
                patch('cogs.squad_cards.run_stats', AsyncMock(return_value=None)) as stats, \
                patch.object(self.cog, 'set_community_name', AsyncMock(return_value=False)):
            await SquadCards.tick.coro(self.squad)
            await self.squad._community_retry_task
        self.assertNotIn('42', self.squad.state['sessions'])
        self.squad.finish_footprint.assert_awaited_once()
        self.squad.close_finished_notices.assert_awaited_once()
        self.assertIn('end_session', [call.args[0].__name__ for call in stats.await_args_list])
        pending = self.squad.state['community_name_updates']['session:s']
        self.assertTrue(pending['clear'])
        self.assertEqual(self.channel.name, '合成公會')
        restarted = SquadCards.__new__(SquadCards)
        restarted.bot, restarted.state = self.bot, json.loads(Path(self.squad.path).read_text())
        restarted.save, restarted.render, restarted.notify_interested = Mock(), AsyncMock(), AsyncMock()
        self.assertEqual(restarted.state['sessions'], {})
        await restarted.retry_community_names()
        await asyncio.gather(*self.cog._mode_tasks.values())
        self.assertEqual(self.channel.name, '原有完整房名')
        self.assertFalse(restarted.state['community_name_updates'])
        restarted.render.assert_not_awaited()
        restarted.notify_interested.assert_not_awaited()
        # A delayed cleanup receipt is safe even after another source takes the room.
        await self.select('新場次公會', source='plan:new')
        await asyncio.gather(*self.cog._mode_tasks.values())
        restarted.state['community_name_updates']['session:s'] = pending
        await restarted.retry_community_names()
        self.assertEqual(self.channel.name, '新場次公會')
        self.assertFalse(restarted.state['community_name_updates'])


class PrivateRecruitmentPickerTests(_RecruitmentFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        from cogs.community_directory import CommunityDirectory
        from test_community_directory import member
        self.directory = CommunityDirectory(self.bot)
        cards = [dict(key=str(n), name=f'Team {n}', game='FC', archived=False) for n in range(26)]
        self.directory.directory = types.SimpleNamespace(cards=lambda: cards, get=lambda key: cards[int(key)])
        self.authorized = member(5, verified=True)
        self.member.roles = list(self.authorized.roles)
        self.bot.fetch_guild = AsyncMock(return_value=types.SimpleNamespace(
            fetch_member=AsyncMock(side_effect=lambda uid: self.authorized)))
        self.enterContext(patch('cogs.squad_cards.interest_topic', return_value=None))
        original = self.interaction()
        original.message.id, original.message.flags.ephemeral = 99, False
        await CardView(self.squad, '42', self.session).edit(original)
        original.edit_original_response.assert_not_awaited()
        self.assertTrue(original.response.send_message.await_args.kwargs['ephemeral'])
        self.settings = original.response.send_message.await_args.kwargs['view']

    async def click(self, view, label='公會（選填／清除）', *, key=None, denied=None):
        i = denied or self.interaction()
        if key is not None:
            item = next(c for c in view.children if isinstance(c, discord.ui.Select))
            item._values = [key]
        else:
            item = next(c for c in view.children if getattr(c, 'label', None) == label)
        if await view.interaction_check(i):
            await item.callback(i)
        if denied:
            i.edit_original_response.assert_not_awaited()
            reply = i.followup.send.await_args or i.response.send_message.await_args
            self.assertTrue(reply.kwargs['ephemeral'])
            return
        i.response.defer.assert_awaited_once_with()
        i.response.send_message.assert_not_awaited()
        i.followup.send.assert_not_awaited()
        i.edit_original_response.assert_awaited_once()
        edit = i.edit_original_response.await_args.kwargs
        self.assertEqual(edit['allowed_mentions'].to_dict(), {'parse': []})
        if isinstance(edit['view'], RecruitmentChoices):
            self.assertIsNone(edit['embed'])
        self.result = edit['content']
        return edit['view']

    async def test_public_settings_entry_rejects_old_card_and_wrong_origin(self):
        view = CardView(self.squad, '42', self.session)
        button = next(b for b in view.children if b.custom_id == 'squad:s')
        for change in ('replaced', 'channel', 'guild', 'missing', 'private', 'deleted'):
            with self.subTest(change=change):
                i = self.interaction()
                i.message.id, i.message.flags.ephemeral = 99, False
                self.session.update(message=99, missing_card=False)
                if change == 'replaced':
                    self.session['message'] = 101
                elif change == 'channel':
                    i.channel_id = 17
                elif change == 'guild':
                    i.guild_id = 17
                elif change == 'missing':
                    i.message = None
                elif change == 'deleted':
                    self.session['missing_card'] = True
                else:
                    i.message.flags.ephemeral = True
                await button.callback(i)
                reply = i.response.send_message.await_args.kwargs
                self.assertTrue(reply['ephemeral'])
                self.assertNotIn('view', reply)
                i.edit_original_response.assert_not_awaited()
        self.squad.save.assert_not_called()
        self.squad.render.assert_not_awaited()
        self.squad.notify_interested.assert_not_awaited()

    async def test_game_change_cannot_rebind_old_settings(self):
        game = next(c for c in self.settings.children if isinstance(c, GamePicker))
        game._values = ['other']
        self.session['message'] = 101
        before = dict(self.session)
        i = self.interaction()
        await game.callback(i)
        self.assertEqual(self.session, before)
        self.assertTrue(i.followup.send.await_args.kwargs['ephemeral'])
        i.edit_original_response.assert_not_awaited()
        self.squad.save.assert_not_called()
        self.squad.render.assert_not_awaited()
        self.squad.notify_interested.assert_not_awaited()

    async def test_replacement_during_render_does_not_issue_rebound_controls(self):
        async def replace(*args, **kwargs):
            self.session['message'] = 101
        self.squad.render.side_effect = replace
        for change in ('game', 'community'):
            with self.subTest(change=change):
                self.session.update(message=99, game='EA SPORTS FC')
                i = self.interaction()
                if change == 'game':
                    item = next(c for c in self.settings.children if isinstance(c, GamePicker))
                    item._values = ['other']
                else:
                    picker = await self.click(self.settings)
                    item = next(c for c in picker.children if isinstance(c, discord.ui.Select))
                    item._values = ['0']
                await item.callback(i)
                self.assertEqual(self.session['message'], 101)
                self.assertIsNone(i.edit_original_response.await_args.kwargs['view'])
                self.assertIn('重新', i.edit_original_response.await_args.kwargs['content'])
                i.followup.send.assert_not_awaited()
        self.squad.notify_interested.assert_not_awaited()
        await self.drain()

    async def test_category_only_picker_fails_closed_when_room_game_changes(self):
        self.session.pop('game')
        self.channel.category = types.SimpleNamespace(name='⚽ EA SPORTS FC 27')
        picker = await self.click(self.settings)
        self.assertEqual(len(picker.children[0].options), 25)
        self.channel.category.name = 'Monster Hunter'
        await self.click(picker, '下一頁', denied=self.interaction())
        await self.click(picker, key='0', denied=self.interaction())
        self.squad.save.assert_not_called()
        self.squad.render.assert_not_awaited()
        self.squad.notify_interested.assert_not_awaited()

    async def test_unknown_or_conflicting_room_never_uses_its_name_for_game(self):
        self.channel.name = 'FC'
        for game, category in (('', None), ('FC', 'Monster Hunter'), ('未識別', None),
                               ('', 'GTA VI'), ('', '💰｜GTA VI'), ('', '💰 GTA VI'),
                               ('', 'FC / WWM'), ('', 'FC 28')):
            with self.subTest(game=game):
                self.directory.directory.get('0')['game'] = 'GTA' if 'GTA' in (category or '') else 'FC'
                self.session['game'] = game
                self.channel.category = types.SimpleNamespace(name=category) if category else None
                picker = await self.click(self.settings)
                self.assertFalse(any(isinstance(c, discord.ui.Select) for c in picker.children))
                self.assertIsInstance(await self.click(picker, '返回招募設定'), RecruitmentChoices)
        self.squad.save.assert_not_called()
        self.squad.notify_interested.assert_not_awaited()

    async def test_directory_game_changed_during_room_check_does_not_write(self):
        picker = await self.click(self.settings)
        async def change():
            self.directory.directory.get('1')['game'] = 'TFT'
            return []
        self.channel.guild.fetch_roles.side_effect = change
        await self.click(picker, key='1', denied=self.interaction())
        self.assertNotIn('community_key', self.session)
        self.squad.save.assert_not_called()
        self.squad.render.assert_not_awaited()
        self.squad.notify_interested.assert_not_awaited()

    async def test_original_settings_select_change_clear_page_and_back(self):
        picker = await self.click(self.settings)
        second = await self.click(picker, '下一頁')
        first = await self.click(second, '上一頁')
        settings = await self.click(first, '返回招募設定')
        self.squad.save.assert_not_called()
        self.squad.render.assert_not_awaited()
        settings = await self.click(await self.click(settings), key='0')
        self.assertIn('Team 0', self.result)
        picker = await self.click(settings)
        self.assertTrue(picker.children[0].options[0].default)
        settings = await self.click(await self.click(picker, '下一頁'), key='25')
        self.assertIn('Team 25', self.result)
        settings = await self.click(await self.click(settings), '不選公會／移除公會')
        self.assertIn('已移除', self.result)
        self.assertIsInstance(settings, RecruitmentChoices)
        self.assertIsNone(self.session['community_key'])
        self.assertEqual(self.session['community_revision'], 3)
        self.assertEqual(self.squad.render.await_count, 3)
        self.assertEqual(self.session['message'], 99)
        self.squad.notify_interested.assert_not_awaited()
        self.destination.send.assert_not_awaited()
        await self.drain()

    async def test_owner_can_remove_then_switch_game_without_reusing_old_settings(self):
        settings = await self.click(await self.click(self.settings), key='0')
        await self.drain()
        self.assertEqual(self.channel.name, 'Team 0')
        game = next(c for c in settings.children if isinstance(c, GamePicker))
        game._values = ['tft']
        denied = self.interaction()
        await game.callback(denied)
        self.assertIn('移除公會', denied.followup.send.await_args.args[0])
        self.assertEqual(self.session['game'], 'EA SPORTS FC')
        settings = await self.click(await self.click(settings), '不選公會／移除公會')
        await self.drain()
        self.assertEqual(self.channel.name, '原有完整房名')
        game = next(c for c in settings.children if isinstance(c, GamePicker))
        game._values = ['tft']
        changed = self.interaction()
        await game.callback(changed)
        picker = await self.click(changed.edit_original_response.await_args.kwargs['view'])
        self.assertFalse(any(isinstance(c, discord.ui.Select) for c in picker.children))
        self.assertIsNone(self.session['community_key'])
        self.squad.notify_interested.assert_not_awaited()
        self.destination.send.assert_not_awaited()

    async def test_public_wrong_owner_and_different_message_never_replaced(self):
        picker = await self.click(self.settings)
        for view, label in [(self.settings, '公會（選填／清除）'), (picker, '下一頁'),
                            (picker, '返回招募設定'), (picker, '不選公會／移除公會')]:
            for change in ('public', 'owner', 'ack', 'foreign', 'id'):
                if view is self.settings and change == 'id':
                    continue
                with self.subTest(label=label, change=change):
                    i = self.interaction()
                    if change == 'public':
                        i.message.flags.ephemeral = False
                    elif change == 'owner':
                        i.message.interaction_metadata.user = types.SimpleNamespace(id=7)
                    elif change == 'foreign':
                        i.user = types.SimpleNamespace(id=8)
                    elif change == 'id':
                        i.message.id += 1
                    else:
                        i.response.is_done.return_value = True
                    await self.click(view, label, denied=i)
        self.squad.save.assert_not_called()

    async def test_revoked_expired_and_stale_controls_are_private(self):
        picker = await self.click(self.settings)
        self.session['community_revision'] = 1
        await self.click(picker, key='1', denied=self.interaction())
        await self.click(picker, '返回招募設定', denied=self.interaction())
        self.session['community_revision'] = 0
        self.member.voice = None
        await self.click(picker, key='0', denied=self.interaction())
        self.member.voice = types.SimpleNamespace(channel=self.channel)
        self.authorized.roles = []
        await self.click(picker, '下一頁', denied=self.interaction())
        await self.click(picker, key='0', denied=self.interaction())
        picker.stop()
        await self.click(picker, '返回招募設定', denied=self.interaction())
        self.squad.save.assert_not_called()
        self.squad.render.assert_not_awaited()

    async def test_last_room_check_requires_current_directory_access(self):
        picker = await self.click(self.settings)
        # Directory access was granted, but the newer room lookup sees revocation.
        self.member.roles = []
        for view, action in ((self.settings, {}), (picker, {'label': '下一頁'}),
                             (picker, {'label': '返回招募設定'}),
                             (picker, {'key': '1'}), (picker, {'label': '不選公會／移除公會'})):
            with self.subTest(action=action), patch.dict(self.session, {}):
                before = dict(self.session)
                await self.click(view, denied=self.interaction(), **action)
                self.assertEqual(self.session, before)
        self.squad.save.assert_not_called()
        self.squad.render.assert_not_awaited()
        self.squad.notify_interested.assert_not_awaited()
        self.destination.send.assert_not_awaited()

    async def test_staff_can_still_navigate_without_verified(self):
        from test_community_directory import member
        for role in ('admin', 'helper'):
            with self.subTest(role=role):
                self.authorized = member(5, **{role: True})
                self.member.roles = list(self.authorized.roles)
                self.member.guild_permissions = self.authorized.guild_permissions
                picker = await self.click(self.settings)
                self.assertIsInstance(await self.click(picker, '返回招募設定'), RecruitmentChoices)

    async def test_first_page_rechecks_room_after_directory_authorization(self):
        fetch_member = self.bot.fetch_guild.return_value.fetch_member
        for change in ('message', 'left', 'read', 'revision', 'ended'):
            with self.subTest(change=change):
                self.member.voice = types.SimpleNamespace(channel=self.channel)
                self.destination.permissions_for.return_value.view_channel = True
                self.session.update(community_revision=0, message=99, ended=None)

                async def authorize(uid, change=change):
                    if change == 'left':
                        self.member.voice = None
                    elif change == 'read':
                        self.destination.permissions_for.return_value.view_channel = False
                    elif change == 'revision':
                        self.session['community_revision'] = 1
                    elif change == 'ended':
                        self.session['ended'] = 123
                    else:
                        self.session['message'] = 101
                    return self.authorized

                fetch_member.reset_mock()
                fetch_member.side_effect = authorize
                await self.click(self.settings, denied=self.interaction())
                fetch_member.assert_awaited_once_with(self.member.id)
        self.squad.save.assert_not_called()
        self.squad.render.assert_not_awaited()
        self.squad.notify_interested.assert_not_awaited()
        self.destination.send.assert_not_awaited()

    async def test_page_requires_the_same_open_session_and_room_access(self):
        picker = await self.click(self.settings)
        for change in ('revision', 'left', 'read', 'message', 'ended'):
            with self.subTest(change=change):
                self.member.voice = types.SimpleNamespace(channel=self.channel)
                self.destination.permissions_for.return_value.view_channel = True
                self.session.update(community_revision=0, message=99, ended=None)
                if change == 'revision':
                    self.session['community_revision'] = 1
                elif change == 'left':
                    self.member.voice = None
                elif change == 'read':
                    self.destination.permissions_for.return_value.view_channel = False
                elif change == 'message':
                    self.session['message'] = 101
                else:
                    self.session['ended'] = 123
                await self.click(picker, '下一頁', denied=self.interaction())
        self.squad.save.assert_not_called()
        self.squad.render.assert_not_awaited()
