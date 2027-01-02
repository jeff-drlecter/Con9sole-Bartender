"""Exercise both draft paths, the persisted plan and the room naming handoff offline."""
import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock, patch
from weakref import WeakSet

import discord
import config
from cogs.squad_plans import CommunityManageView, ManageView, PlanView, prepare_plan_voice, update_room_panels
from features.community_directory import Directory
from features.plan_browse_ui import InstantDraft, draft_form
from features.plan_community import sync_community_rooms
from features.plan_delivery_ui import Draft
from features.plan_services import fresh_source as real_fresh_source
from features.squad_plans import PlanBook


class PlanCommunityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = int(time.time()) // 60 * 60
        self.book = PlanBook(folder / 'plans.json', clock=lambda: self.now)
        self.member = N(id=42, display_name='Host', bot=False, roles=[])
        self.guild = N(id=config.GUILD_ID, me=N(id=9), fetch_member=AsyncMock(return_value=self.member))
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.id, self.channel.name, self.channel.guild = 200, 'fc-吹水組隊', self.guild
        self.channel.category_id, self.channel.category = 40, N(name='EA SPORTS FC')
        self.channel.send = AsyncMock(return_value=N(id=222))
        self.room = MagicMock(spec=discord.VoiceChannel)
        self.room.id, self.room.guild = 300, self.guild
        self.temp = N(room_for_plan=AsyncMock(return_value=self.room), set_community_name=AsyncMock(return_value=True))
        self.directory = Directory(folder / 'directory.json', config.GUILD_ID)
        # A short ID can also occur in a legitimate Discord timestamp such as <t:1798765080:F>.
        self.pic_id = 987654321012345678
        self.team = self.directory.save('team-a', create=True, name='Entry Level', game='FC',
                                        pic_id=self.pic_id, notes='PIC note', status='open')
        self.modules = {'TempVC': self.temp, 'SquadCards': N(state={'settings': {'routes': {'40': 200}}}),
                        'CommunityDirectory': N(directory=self.directory)}
        bot = N(user=N(id=9), get_cog=self.modules.get, get_channel=lambda ident: {300: self.room, 200: self.channel}.get(ident))
        self.channel.fetch_message = AsyncMock(return_value=N(id=222, author=bot.user))
        self.cog = N(book=self.book, bot=bot, lock=asyncio.Lock(), refresh=AsyncMock(return_value=True),
                     refresh_card=AsyncMock(return_value=True))
        self.data = dict(game='FC', mode='Clubs 球會', party=1, start=self.now + 3600, capacity=3)
        self.enterContext(patch('cogs.squad_plans.allowed', return_value=True))
        self.enterContext(patch('features.plan_services.fresh_source', new=AsyncMock(return_value=(self.member, self.channel))))
        self.enterContext(patch('features.plan_browse_ui.fresh_source', new=AsyncMock(return_value=(self.member, self.channel))))
        self.enterContext(patch('features.plan_community.fresh_source', new=AsyncMock(return_value=(self.member, self.channel))))
        self.enterContext(patch('features.member_activity.complete_task', new=AsyncMock()))

    def click(self, uid=42):
        return N(user=self.member if uid == 42 else N(id=uid), guild=self.guild, guild_id=self.guild.id,
                 channel=self.channel, channel_id=self.channel.id, edit_original_response=AsyncMock(),
                 response=N(defer=AsyncMock(), send_message=AsyncMock(), is_done=lambda: False),
                 followup=N(send=AsyncMock()))

    def create(self, key='team-a'):
        plan = self.book.create(owner=42, guild=self.guild.id, channel=200, community_key=key, **self.data)
        self.book.publish(plan['id'], 222)
        return self.book.get(plan['id'])

    async def test_private_picker_through_to_confirmed_public_card(self):
        from cogs.community_directory import CommunityDirectory
        from test_community_directory import member
        from test_squad_community_selection import SquadCommunityTests

        actor = member(42, verified=True)
        guild = N(fetch_member=AsyncMock(return_value=actor))
        self.cog.bot.fetch_guild = AsyncMock(return_value=guild)
        directory = CommunityDirectory(self.cog.bot)
        directory.directory = self.directory
        self.modules['CommunityDirectory'] = directory
        self.directory.save('other', create=True, name='燕雲會', game='燕雲十六聲',
                            pic_id=123, notes='', status='open')
        fixture = SquadCommunityTests()
        self.channel.category = N(name='共用區')
        for game, key in (('FC27', 'team-a'), ('WWM', 'other'), ('TFT', None), ('other', None)):
            with self.subTest(game=game):
                draft = Draft(self.cog, self.channel, self.member, dict(self.data, game=game))
                inter = fixture.interaction(uid=42, source_owner=42)
                inter.guild = self.guild
                await next(b for b in draft.children if b.label == '選擇公會（選填）').callback(inter)
                ui = fixture.result(inter)['view']
                keys = [op.value for item in ui.children if isinstance(item, discord.ui.Select)
                        for op in item.options]
                self.assertEqual(keys, [key] if key else [])
                click = fixture.interaction(uid=42, source_owner=42)
                click.guild = self.guild
                await fixture.click(ui, key=key, label=None if key else '不選公會／移除公會', interaction=click)
                self.assertEqual(draft.data.get('community_key'), key)
                await draft.publish.callback(self.click())
                self.channel.send.assert_awaited_once()
                self.assertEqual(self.channel.send.await_args.kwargs['allowed_mentions'].to_dict(), {'parse': []})
                self.channel.send.reset_mock()
                plan = next(p for p in self.book.all() if p['game'] == game)
                self.assertEqual(plan.get('community_key'), key)
                self.book.act(plan['id'], 42, 'cancel')  # Respect the existing per-host open plan limit.

    async def test_select_and_publish_on_both_drafts(self):
        for draft in (InstantDraft(self.cog, self.channel, 42, dict(game='FC', mode='Clubs 球會', party=1, missing=2), self.member),
                      Draft(self.cog, self.channel, self.member, self.data)):
            with self.subTest(type=type(draft).__name__):
                async def choose(interaction, bot, selected, *, game, current_key, is_current):
                    self.assertTrue(is_current())
                    self.assertEqual(game, 'FC')
                    self.assertIsNone(current_key)
                    await selected(self.click(), 'team-a')

                with patch('features.plan_community.choose_community', side_effect=choose):
                    button = next(b for b in draft.children if b.label == '選擇公會（選填）')
                    await button.callback(self.click())
                self.assertIn('Clubs 球會．Entry Level', draft.summary())
                await draft.publish.callback(self.click())
                posted = self.channel.send.await_args.kwargs
                self.assertIn('Entry Level', str(posted['embed'].to_dict()))
                self.assertNotIn(str(self.pic_id), str(posted['embed'].to_dict()))
                self.assertNotIn('PIC note', str(posted['embed'].to_dict()))
                self.assertTrue(any(b.label == '查看公會' for b in posted['view'].children))
                self.assertEqual(posted['allowed_mentions'].to_dict(), {'parse': []})
                self.channel.send.reset_mock()
        reopened = PlanBook(self.book.path).all()
        self.assertEqual([p['community_key'] for p in reopened], ['team-a', 'team-a'])
        self.assertEqual({p['instant'] for p in reopened}, {False, True})

    async def test_edit_instant_draft_preserves_alias_and_drops_cross_game_or_unknown_selection(self):
        self.channel.category = None
        seed = dict(game='FC', mode='', party=1, missing=2, community_key='team-a')
        for game, key in [('EA SPORTS FC 27', 'team-a'), ('Monster Hunter', None), ('未知', None)]:
            with self.subTest(game=game):
                form = draft_form(self.cog, self.channel, 42, seed)
                form.game._value = game
                click = self.click()
                await form.on_submit(click)
                updated = click.response.send_message.await_args.kwargs['view']
                self.assertEqual(updated.seed.get('community_key'), key)
                self.assertEqual('Entry Level' in updated.summary(), bool(key))
        self.channel.send.assert_not_awaited()

    async def test_stale_draft_selection_and_directory_change_before_publish_cannot_post(self):
        for draft in (InstantDraft(self.cog, self.channel, 42, dict(game='FC', mode='', party=1, missing=2), self.member),
                      Draft(self.cog, self.channel, self.member, self.data)):
            with self.subTest(draft=type(draft).__name__):
                data = draft.seed if isinstance(draft, InstantDraft) else draft.data
                self.directory.save('team-a', game='FC')
                with patch('features.plan_community.choose_community', AsyncMock()) as picker:
                    await next(b for b in draft.children if b.label == '選擇公會（選填）').callback(self.click())
                selected = picker.await_args.args[2]
                data['game'] = 'Monster Hunter'
                self.assertFalse(picker.await_args.kwargs['is_current']())
                await selected(self.click(), 'team-a')
                self.assertNotIn('community_key', data)
                data['game'] = 'FC'
                self.directory.save('team-a', game='Monster Hunter')
                await selected(self.click(), 'team-a')
                self.assertNotIn('community_key', data)
                self.directory.save('team-a', game='FC')
                await selected(self.click(), 'team-a')
                self.assertEqual(data['community_key'], 'team-a')
                self.directory.save('team-a', game='Monster Hunter')
                click = self.click()
                await draft.publish.callback(click)
                self.assertIn('遊戲不符', click.followup.send.await_args.args[0])
                self.channel.send.assert_not_awaited()
                self.assertEqual(self.book.all(), [])

    async def test_unknown_game_can_publish_and_open_room_without_a_community(self):
        self.channel.category = None
        draft = Draft(self.cog, self.channel, self.member, dict(self.data, game='尚未登錄的遊戲'))
        await draft.publish.callback(self.click())
        self.channel.send.assert_awaited_once()
        plan, = self.book.all()
        self.assertNotIn('community_key', plan)
        self.assertIn('加入語音', await prepare_plan_voice(self.cog, self.click(), plan))
        self.temp.set_community_name.assert_not_awaited()

    async def test_open_room_apply_once_and_recover_after_reboot(self):
        p = self.create()
        self.temp.set_community_name.return_value = False
        result = await prepare_plan_voice(self.cog, self.click(), p)
        self.assertIn('加入語音', result)
        self.assertIn('待同步', result)
        self.cog.book = PlanBook(self.book.path, clock=lambda: self.now)
        self.temp.set_community_name.return_value = True
        self.assertTrue(await sync_community_rooms(self.cog, self.cog.book.get(p['id'])))
        await prepare_plan_voice(self.cog, self.click(), self.cog.book.get(p['id']))
        self.temp.room_for_plan.assert_awaited_once()
        self.assertEqual(self.temp.set_community_name.await_count, 2)
        self.temp.set_community_name.assert_awaited_with(self.room, 'Entry Level', owner_id=42,
                                                        source=f"plan:{p['id']}", mode='Clubs 球會')
        self.assertNotIn('community_rooms_pending', self.cog.book.get(p['id']))

    async def test_archived_before_open_and_unselected_legacy(self):
        p = self.create(key=None)
        self.assertNotIn('community_key', p)
        self.assertNotIn('查看公會', [b.label for b in PlanView(self.cog, p).children])
        result = await prepare_plan_voice(self.cog, self.click(), p)
        self.assertIn('加入語音', result)
        self.temp.set_community_name.assert_not_awaited()
        self.book.act(p['id'], 42, 'cancel')
        tagged = self.create()
        self.directory.save('team-a', archived=True)
        await prepare_plan_voice(self.cog, self.click(), tagged)
        self.temp.set_community_name.assert_awaited_once_with(self.room, None, owner_id=42, source=f"plan:{tagged['id']}", mode='')

    async def test_remove_from_live_plan_preserves_rsvp_and_blocks_stale_picker(self):
        p = self.create()
        self.book.act(p['id'], 43, 'join')
        bound = self.book.link_voice(p['id'], 42, 300)
        self.book.sync_session(p['id'], 300, 'session1')
        with self.assertRaises(ValueError):
            self.book.set_community(p['id'], 43, None, expected=bound)
        with self.assertRaises(ValueError):
            self.book.set_community(p['id'], 42, None, expected=p)
        updated = self.book.set_community(p['id'], 42, None, expected=bound)
        self.assertEqual(updated['members'], [43])
        self.assertEqual(updated['status'], 'live')
        self.assertTrue(await sync_community_rooms(self.cog, updated))
        self.temp.set_community_name.assert_awaited_once_with(self.room, None, owner_id=42, source=f"plan:{p['id']}", mode='')

    async def test_non_owner_cannot_open_picker_from_management(self):
        p = self.create()
        with patch('features.plan_community.choose_community', new=AsyncMock()) as picker:
            click = self.click(43)
            with patch('features.plan_services.fresh_source', AsyncMock(return_value=(click.user, self.channel))):
                await ManageView(self.cog, p['id'], False, True).community.callback(click)
        picker.assert_not_awaited()
        click.followup.send.assert_awaited_once()

    async def test_change_game_releases_previous_room_and_unrelated_community(self):
        p = self.create()
        p = self.book.act(p['id'], 42, 'edit', changes=dict(self.data, game='FC27'))
        self.assertEqual(p['community_key'], 'team-a')
        self.book.link_voice(p['id'], 42, 300)
        edited = self.book.act(p['id'], 42, 'edit', changes=dict(self.data, game='GTA'))
        self.assertNotIn('voice', edited)
        self.assertNotIn('community_key', edited)
        await sync_community_rooms(self.cog, edited)
        self.temp.set_community_name.assert_awaited_once_with(self.room, None, owner_id=42, source=f"plan:{p['id']}", mode='')

    def staff(self, *, admin=False, verified=True):
        member = MagicMock(spec=discord.Member)
        member.id, member.bot, member.voice = 43, False, None
        member.guild_permissions = discord.Permissions(administrator=admin)
        member.roles = ([] if admin else [N(id=8, name='helpers')])
        if verified:
            member.roles.append(N(id=config.VERIFIED_ROLE_ID, name='Verified'))
        return member

    def staff_click(self, member):
        click = self.click()
        click.user, click.message = member, N(id=222)
        click.response.is_done = lambda: click.response.defer.await_count > 0
        return click

    def staff_transport(self, member):
        self.guild.fetch_member.return_value = member
        self.guild.fetch_roles = AsyncMock(return_value=member.roles)
        self.guild.fetch_channel = AsyncMock(side_effect=lambda ident: {200: self.channel, 300: self.room}[ident])
        self.channel.permissions_for.return_value = N(view_channel=True, read_message_history=True, send_messages=True)
        self.room.permissions_for.return_value = N(view_channel=True, connect=True)
        self.enterContext(patch('features.plan_services.fresh_source', real_fresh_source))
        self.enterContext(patch('features.tempvc_storage.creator_id', return_value=42))
        self.enterContext(patch('utils.is_temp_vc_id', return_value=True))

    async def staff_picker(self, plan, member):
        # Reconstruct persistent view from stored plan, like restart dispatch of the old card.
        self.cog.book = PlanBook(self.book.path, clock=lambda: self.now)
        plan = self.cog.book.get(plan['id'])
        view = PlanView(self.cog, plan)
        click = self.staff_click(member)
        await next(b for b in view.children if b.custom_id == f"plan:{plan['id']}:manage").callback(click)
        sent = click.followup.send if click.response.is_done() else click.response.send_message
        panel = next(call.kwargs['view'] for call in sent.call_args_list if 'view' in call.kwargs)
        with patch('features.plan_community.choose_community', AsyncMock()) as picker:
            action = self.staff_click(member)
            action.data = {'custom_id': panel.community.custom_id}
            if isinstance(panel, ManageView):
                self.assertTrue(await panel.interaction_check(action))
            self.assertFalse(panel.community.disabled)
            await panel.community.callback(action)
            picker.assert_awaited_once()
            self.assertEqual(picker.await_args.kwargs['game'], plan['game'])
        return panel, picker.call_args.args[2], click

    async def test_original_plan_picker_rechecks_plan_and_directory_game_before_writing(self):
        p = self.create(key=None)
        with patch('features.plan_community.choose_community', AsyncMock()) as picker:
            await ManageView(self.cog, p['id'], True, False).community.callback(self.click())
        selected = picker.await_args.args[2]
        self.directory.save('team-a', game='Monster Hunter')
        await selected(self.click(), 'team-a')
        self.assertNotIn('community_key', self.book.get(p['id']))
        self.book.act(p['id'], 42, 'edit', changes=dict(self.data, game='Monster Hunter'))
        self.assertFalse(picker.await_args.kwargs['is_current']())
        await selected(self.click(), 'team-a')
        self.assertNotIn('community_key', self.book.get(p['id']))
        self.cog.refresh.assert_not_awaited()

    async def test_linked_plan_room_rejects_directory_change_after_picker_opens(self):
        p = self.create(key=None)
        self.book.link_voice(p['id'], 42, 300)
        helper = self.staff()
        self.staff_transport(helper)
        _, selected, _ = await self.staff_picker(p, helper)
        self.directory.save('team-a', game='TFT')
        await selected(self.staff_click(helper), 'team-a')
        self.assertNotIn('community_key', self.cog.book.get(p['id']))
        self.temp.set_community_name.assert_not_awaited()
        self.cog.refresh_card.assert_not_awaited()

    async def test_directory_game_changed_before_room_open_skips_name_without_editing_old_plan(self):
        from cogs.squad_plans import SquadPlans
        p = self.create()
        self.directory.save('team-a', game='TFT')
        self.assertIn('加入語音', await prepare_plan_voice(self.cog, self.click(), p))
        self.temp.set_community_name.assert_awaited_once_with(
            self.room, None, owner_id=42, source=f"plan:{p['id']}", mode='')
        self.assertEqual(self.book.get(p['id'])['community_key'], 'team-a')
        message = self.channel.fetch_message.return_value
        message.edit = AsyncMock()
        self.assertTrue(await SquadPlans.refresh_card(self.cog, self.book.get(p['id'])))
        rendered = message.edit.await_args.kwargs
        self.assertNotIn('Entry Level', str(rendered['embed'].to_dict()))
        self.assertNotIn('查看公會', [b.label for b in rendered['view'].children])

    async def test_old_card_staff_outside_room_select_replace_remove_and_restart(self):
        p = self.create(key=None)
        self.book.link_voice(p['id'], 42, 300)
        self.book.sync_session(p['id'], 300, 'live')
        helper = self.staff()
        self.staff_transport(helper)
        panel, selected, _ = await self.staff_picker(p, helper)
        self.assertIsInstance(panel, ManageView)
        self.assertTrue(all(getattr(panel, name).disabled for name in ('edit', 'cancel', 'start', 'delivery')))
        await selected(self.staff_click(helper), 'team-a')
        self.assertEqual(self.cog.book.get(p['id'])['community_key'], 'team-a')
        self.temp.set_community_name.assert_awaited_with(self.room, 'Entry Level', owner_id=42,
                                                       source=f"plan:{p['id']}", mode='Clubs 球會')
        self.directory.save('team-b', create=True, name='另一公會', game='FC', pic_id=self.pic_id, notes='', status='open')
        admin = self.staff(admin=True)
        self.guild.fetch_member.return_value = admin
        panel, selected, _ = await self.staff_picker(p, admin)
        self.assertFalse(panel.cancel.disabled)  # Existing Admin cancel stays available.
        await selected(self.staff_click(admin), 'team-b')
        self.assertEqual(self.cog.book.get(p['id'])['community_key'], 'team-b')
        _, selected, _ = await self.staff_picker(p, admin)
        await selected(self.staff_click(admin), None)
        self.assertNotIn('community_key', self.cog.book.get(p['id']))
        self.temp.set_community_name.assert_awaited_with(self.room, None, owner_id=42, source=f"plan:{p['id']}", mode='')
        self.assertEqual(self.cog.book.get(p['id'])['status'], 'live')

    async def test_unverified_helper_only_gets_community_no_roster_or_room_controls(self):
        p = self.create()
        self.book.link_voice(p['id'], 42, 300)
        helper = self.staff(verified=False)
        self.staff_transport(helper)
        panel, selected, click = await self.staff_picker(p, helper)
        self.assertIsInstance(panel, CommunityManageView)
        self.assertEqual(len(panel.children), 1)
        self.assertEqual(click.followup.send.await_count, 1)
        self.assertNotIn('原有', click.followup.send.call_args.args[0])
        await selected(self.staff_click(helper), None)
        self.assertNotIn('community_key', self.cog.book.get(p['id']))

    async def test_staff_selection_rechecks_revocation_room_source_and_stale_state(self):
        p = self.create()
        self.book.link_voice(p['id'], 42, 300)
        helper = self.staff()
        self.staff_transport(helper)
        _, selected, _ = await self.staff_picker(p, helper)
        revoked = self.staff(verified=False)
        revoked.roles = []
        self.guild.fetch_member.return_value = revoked
        await selected(self.staff_click(helper), None)
        self.assertEqual(self.cog.book.get(p['id'])['community_key'], 'team-a')
        self.guild.fetch_member.return_value = helper
        for permission, name in ((self.channel.permissions_for.return_value, 'view_channel'),
                                 (self.channel.permissions_for.return_value, 'read_message_history'),
                                 (self.room.permissions_for.return_value, 'connect')):
            setattr(permission, name, False)
            await selected(self.staff_click(helper), None)
            self.assertEqual(self.cog.book.get(p['id'])['community_key'], 'team-a')
            setattr(permission, name, True)
        with patch('features.tempvc_storage.creator_id', return_value=99):
            await selected(self.staff_click(helper), None)
        self.channel.fetch_message.return_value.author = N(id=999)
        await selected(self.staff_click(helper), None)
        self.channel.fetch_message.return_value.author = self.cog.bot.user
        self.cog.book.act(p['id'], 42, 'cancel')
        await selected(self.staff_click(helper), None)
        self.temp.set_community_name.assert_not_awaited()

    async def test_staff_cannot_edit_unstarted_plan_or_forged_card(self):
        helper = self.staff()
        self.staff_transport(helper)
        p = self.create()
        with patch('features.plan_community.choose_community', AsyncMock()) as picker:
            await ManageView(self.cog, p['id'], False, True, community_staff=True).community.callback(self.staff_click(helper))
            picker.assert_not_awaited()
        with self.assertRaises(ValueError):
            self.book.set_community(p['id'], helper.id, None, expected=p, community_staff=True)
        self.book.link_voice(p['id'], 42, 300)
        click = self.staff_click(helper)
        click.message.id = 999
        await PlanView(self.cog, self.book.get(p['id'])).handle(click, 'manage')
        self.assertNotIn('view', click.response.send_message.call_args.kwargs)

    async def test_owner_and_ordinary_roster_do_not_fetch_staff_room(self):
        p = self.create()
        self.book.link_voice(p['id'], 42, 300)
        owner = self.staff(admin=True)
        owner.id = 42
        self.staff_transport(owner)
        self.guild.fetch_channel.side_effect = lambda ident: self.channel if ident == 200 else (_ for _ in ()).throw(AssertionError('owner room read'))
        with patch('features.plan_community.choose_community', AsyncMock()) as picker:
            await ManageView(self.cog, p['id'], True, True).community.callback(self.staff_click(owner))
            picker.assert_awaited_once()
        ordinary = self.staff()
        ordinary.roles = [N(id=config.VERIFIED_ROLE_ID, name='Verified')]
        self.guild.fetch_member.reset_mock()
        click = self.staff_click(ordinary)
        await PlanView(self.cog, self.book.get(p['id'])).handle(click, 'manage')
        self.guild.fetch_member.assert_not_awaited()
        self.assertTrue(click.response.send_message.call_args.kwargs['view'].community.disabled)

    async def open_live_panel(self, *, with_member=True, gathering=False, ephemeral=True):
        from cogs.squad_plans import SquadPlans
        from features.plan_delivery import options
        self.data.update(assembly_host=True, delivery_options=options(1, 3))
        key = self.create()['id']
        if with_member:
            self.book.act(key, 43, 'join_due')
            self.book.act(key, 43, 'remind_on')
            self.book.act(key, 43, 'late')
        self.now += 3600
        plan = self.book.link_voice(key, 42, 300)
        if not gathering:
            plan = self.book.sync_session(key, 300, 'room-session')
        host = self.staff(admin=True)
        host.id, host.voice = 42, N(channel=self.room)
        self.room.category_id = self.channel.category_id
        self.staff_transport(host)
        self.enterContext(patch('features.plan_live.is_temp_vc_id', return_value=True))
        self.message = self.channel.fetch_message.return_value
        self.message.edit = AsyncMock()
        self.cog.refresh_card = lambda p: SquadPlans.refresh_card(self.cog, p)
        click = self.staff_click(host)
        self.cog.room_panels = WeakSet()
        self.private = MagicMock(spec=discord.InteractionMessage)
        self.private.id, self.private.guild = 333, self.guild
        self.private.flags = discord.MessageFlags(ephemeral=ephemeral)
        click.response.send_message.return_value = N(resource=self.private)
        control = next(b for b in PlanView(self.cog, plan).children if b.custom_id == f'plan:{key}:manage')
        self.assertEqual(control.label, '名單／房控')
        click.type = discord.InteractionType.component
        click.message.flags = discord.MessageFlags(ephemeral=False)
        click.data = dict(custom_id=control.custom_id, component_type=discord.ComponentType.button.value)
        await control.callback(click)
        self.assertTrue(click.response.send_message.call_args.kwargs['ephemeral'])
        self.panel = click.response.send_message.call_args.kwargs['view']
        self.host = host
        return plan

    async def press_room_button(self, label, *, allowed=True):
        action = self.staff_click(self.host)
        action.type = discord.InteractionType.component
        action.message = N(id=333, flags=discord.MessageFlags(ephemeral=True))
        action.response.send_modal = AsyncMock()
        button = next(b for b in self.panel.children if b.label == label)
        self.assertFalse(button.disabled)
        action.data = dict(custom_id=button.custom_id, component_type=discord.ComponentType.button.value)
        self.assertEqual(await self.panel.interaction_check(action), allowed)
        if allowed:
            await button.callback(action)
        return action

    async def live_form(self, label):
        action = await self.press_room_button(label)
        action.response.send_modal.assert_awaited_once()
        action.response.send_message.assert_not_awaited()
        action.response.defer.assert_not_awaited()
        return action.response.send_modal.call_args.args[0]

    def assert_room_unchanged(self, plan):
        self.assertEqual(self.book.get(plan['id']), plan)
        self.message.edit.assert_not_awaited()
        self.channel.send.assert_not_awaited()
        self.temp.set_community_name.assert_not_awaited()
        self.room.edit.assert_not_awaited()
        self.cog.refresh.assert_not_awaited()

    async def test_gathering_buttons_open_latest_live_form_before_panel_refresh(self):
        from features.plan_live import LiveForm
        p = await self.open_live_panel(gathering=True)
        # Keep the original private buttons while only the book advances.
        live = self.book.sync_session(p['id'], 300, 'room-session')
        with self.subTest(first_click=True):
            first = await self.live_form('修改房名')
            self.assertEqual((first.kind, first.plan), ('name', live))
            self.assert_room_unchanged(live)

        live = self.book.edit_live(live, 42, mode='Rush', missing=2, alias='週末球局')
        for label, kind in (('修改房名', 'name'), ('修改語音上限', 'limit'), ('修改玩法／尚欠人數', 'details')):
            with self.subTest(label=label):
                form = await self.live_form(label)
                self.assertIsInstance(form, LiveForm)
                self.assertEqual((form.kind, form.plan), (kind, live))
                if kind == 'name':
                    self.assertEqual(form.name.default, '週末球局')
                elif kind == 'limit':
                    self.assertIsInstance(form.limit, discord.ui.TextInput)
                else:
                    self.assertEqual((form.mode.default, form.missing.default), ('Rush', '2'))
                self.assert_room_unchanged(live)

    async def test_auto_refresh_only_private_reply_once_with_stable_controls(self):
        p = await self.open_live_panel(gathering=True)
        controls = {b.label: b.custom_id for b in self.panel.children}
        self.assertIn('取消約局', controls)
        live = self.book.sync_session(p['id'], 300, 'room-session')
        update_room_panels(self.cog, live)
        update_room_panels(self.cog, live)
        await self.panel.refresh_task
        self.assertFalse(self.cog.room_panels)
        self.private.edit.assert_awaited_once()
        args = self.private.edit.await_args.kwargs
        self.assertIs(args['view'], self.panel)
        self.assertIn('語音已開局', args['content'])
        self.assertIn('按卡加入 1 人', args['content'])
        self.assertEqual(args['allowed_mentions'].to_dict(), {'parse': []})
        del controls['取消約局']
        self.assertEqual({b.label: b.custom_id for b in self.panel.children}, controls)
        self.assertEqual((await self.live_form('修改語音上限')).plan, live)
        self.assert_room_unchanged(live)

    async def test_public_message_cannot_be_targeted_for_refresh(self):
        p = await self.open_live_panel(gathering=True, ephemeral=False)
        self.assertFalse(self.cog.room_panels)
        live = self.book.sync_session(p['id'], 300, 'room-session')
        update_room_panels(self.cog, live)
        self.private.edit.assert_not_awaited()
        self.assert_room_unchanged(live)

    async def test_refresh_uses_current_names_for_join_and_leave(self):
        p = await self.open_live_panel(gathering=True)
        self.book.act(p['id'], 43, 'leave')
        self.book.act(p['id'], 44, 'join')
        self.book.act(p['id'], 45, 'join')
        live = self.book.sync_session(p['id'], 300, 'room-session')
        update_room_panels(self.cog, live)
        await self.panel.refresh_task
        result = self.private.edit.await_args.kwargs
        self.assertIn('按卡加入 2 人', result['content'])
        rows = [e.description for e in result['embeds']]
        self.assertEqual(len(rows), 3)
        self.assertIn('<@44>', rows[1])
        self.assertIn('<@45>', rows[2])
        self.assert_room_unchanged(live)

    async def test_refresh_crossing_page_boundary_keeps_controls_and_opens_private_roster(self):
        self.data['capacity'] = 8
        p = await self.open_live_panel(gathering=True)
        for uid in range(44, 49):
            self.book.act(p['id'], uid, 'join')
        live = self.book.sync_session(p['id'], 300, 'room-session')
        update_room_panels(self.cog, live)
        await self.panel.refresh_task
        result = self.private.edit.await_args.kwargs
        self.assertEqual(result['embeds'], [])
        self.assertIn('按卡加入 6 人', result['content'])
        action = await self.press_room_button('查看完整名單')
        action.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        page = action.edit_original_response.await_args.kwargs
        self.assertEqual(len(page['embeds']), 6)
        self.assertIn('1/2', page['content'])
        self.assertFalse(page['view'].forward.disabled)
        self.assertEqual((await self.live_form('修改房名')).plan, live)
        self.assert_room_unchanged(live)

    async def test_cancel_rechecks_bound_voice_inside_lock(self):
        p = await self.open_live_panel(gathering=True)
        action = self.staff_click(self.host)
        action.data = dict(custom_id=self.panel.cancel.custom_id)
        async with self.cog.lock:
            self.assertTrue(await self.panel.interaction_check(action))
            cancel = asyncio.create_task(self.panel.cancel.callback(action))
            await asyncio.sleep(0)
            action.response.defer.assert_awaited_once()
            self.book.release_voice(p['id'])
            other = self.book.link_voice(p['id'], 42, 301)
        await cancel
        self.assertIn('未取消', action.followup.send.await_args.args[0])
        await self.press_room_button('活動／報名提醒', allowed=False)
        self.assert_room_unchanged(other)

    async def test_host_panel_used_to_start_voice_gains_room_buttons(self):
        p = self.create()
        self.cog.room_panels = WeakSet()
        private = N(guild=self.guild, edit=AsyncMock())
        panel = ManageView(self.cog, p['id'], True, False, plan=p)
        panel.watch(private)
        await prepare_plan_voice(self.cog, self.click(), p)
        self.assertEqual(panel.bound['voice'], self.room.id)
        private.edit.assert_not_awaited()
        live = self.book.sync_session(p['id'], self.room.id, 'room-session')
        update_room_panels(self.cog, live)
        await panel.refresh_task
        private.edit.assert_awaited_once()
        labels = {b.label for b in panel.children}
        self.assertTrue({'修改房名', '修改語音上限', '修改玩法／尚欠人數', '選擇／移除公會'} <= labels)
        self.assertFalse({'開局／連接語音', '取消約局'} & labels)
        self.channel.send.assert_not_awaited()

    async def test_revoked_access_suppresses_private_update(self):
        p = await self.open_live_panel(gathering=True)
        self.channel.permissions_for.return_value.view_channel = False
        live = self.book.sync_session(p['id'], 300, 'room-session')
        update_room_panels(self.cog, live)
        await self.panel.refresh_task
        self.private.edit.assert_not_awaited()
        self.assert_room_unchanged(live)

    async def test_end_during_refresh_does_not_revive_controls(self):
        p = await self.open_live_panel(gathering=True)
        live = self.book.sync_session(p['id'], 300, 'room-session')
        async def finish(*args):
            self.book.sync_session(p['id'], 300, 'room-session', ended=True)
            return self.host, self.channel
        with patch('features.plan_services.source', side_effect=finish):
            update_room_panels(self.cog, live)
            await self.panel.refresh_task
        self.private.edit.assert_not_awaited()
        self.assertEqual(self.book.get(p['id'])['status'], 'ended')
        self.channel.send.assert_not_awaited()

    async def test_dismissed_private_panel_never_reposts_or_sends_alerts(self):
        p = await self.open_live_panel(gathering=True)
        self.private.edit.side_effect = OSError()
        live = self.book.sync_session(p['id'], 300, 'room-session')
        update_room_panels(self.cog, live)
        await self.panel.refresh_task
        self.private.edit.assert_awaited_once()
        self.assertEqual((await self.live_form('修改房名')).plan, live)
        self.assert_room_unchanged(live)

    async def test_open_form_accepts_only_the_single_start_revision(self):
        p = await self.open_live_panel(gathering=True)
        form = await self.live_form('修改玩法／尚欠人數')
        form.mode._value, form.missing._value = 'Rush', '2'
        live = self.book.sync_session(p['id'], 300, 'room-session')
        await form.on_submit(self.staff_click(self.host))
        saved = self.book.get(p['id'])
        self.assertEqual(saved['mode'], 'Rush')
        for field in ('message', 'members', 'session', 'reminders', 'delivery', 'assembly'):
            self.assertEqual(saved[field], live[field])
        self.message.edit.assert_awaited_once()
        self.channel.send.assert_not_awaited()

    async def test_open_form_rejects_signup_and_start_together(self):
        p = await self.open_live_panel(gathering=True)
        form = await self.live_form('修改房名')
        form.name._value = '不可覆蓋'
        self.book.act(p['id'], 45, 'join')
        live = self.book.sync_session(p['id'], 300, 'room-session')
        await form.on_submit(self.staff_click(self.host))
        self.assert_room_unchanged(live)

    async def assert_room_rejected(self, current):
        with patch.object(self.book, 'get', return_value=current):
            action = await self.press_room_button('修改房名', allowed=False)
        action.response.send_modal.assert_not_awaited()
        action.response.send_message.assert_awaited_once()
        self.assertTrue(action.response.send_message.call_args.kwargs['ephemeral'])

    async def test_gathering_buttons_reject_replaced_room_card_or_ended_session(self):
        p = await self.open_live_panel(gathering=True)
        live = self.book.sync_session(p['id'], 300, 'room-session')
        for change in (dict(voice=301), dict(message=223)):
            with self.subTest(change=change):
                await self.assert_room_rejected(dict(live, **change))
                self.assert_room_unchanged(live)
        ended = self.book.sync_session(p['id'], 300, 'room-session', ended=True, footprint=323)
        await self.assert_room_rejected(ended)
        self.assert_room_unchanged(ended)

    async def test_live_buttons_reject_different_bound_session(self):
        live = await self.open_live_panel()
        await self.assert_room_rejected(dict(live, session='another-session'))
        self.assert_room_unchanged(live)

    async def test_live_original_message_only_and_same_occurrence_after_restart(self):
        before = await self.open_live_panel()
        form = await self.live_form('修改玩法／尚欠人數')
        self.assertEqual(form.missing.default, '1')
        form.mode._value, form.missing._value = 'Rush', '2'
        click = self.staff_click(self.host)
        await form.on_submit(click)
        click.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.message.edit.assert_awaited_once()
        args = self.message.edit.call_args.kwargs
        self.assertIn('尚欠 2 人', args['embed'].description)
        self.assertIn('Rush', args['embed'].description)
        self.assertEqual(args['allowed_mentions'].to_dict()['parse'], [])
        self.assertNotIn('content', args)
        self.temp.set_community_name.assert_awaited_once_with(self.room, 'Entry Level', owner_id=42,
            source=f"plan:{before['id']}", mode='Rush')
        await form.on_submit(self.staff_click(self.host))
        self.message.edit.assert_awaited_once()
        self.channel.send.assert_not_awaited()
        self.cog.refresh.assert_not_awaited()
        saved = PlanBook(self.book.path, clock=lambda: self.now).get(before['id'])
        self.assertEqual((saved['mode'], saved['capacity']), ('Rush', 4))
        for field in ('id', 'message', 'start', 'voice', 'session', 'status', 'members', 'party', 'late',
                      'reminders', 'withdrawn', 'assembly', 'delivery', 'unconfirmed', 'community_key'):
            self.assertEqual(saved[field], before[field], field)
        self.assertEqual(saved['live_edits'][0]['mode'], before['mode'])

    async def test_custom_name_survives_community_and_mode_until_cleared(self):
        p = await self.open_live_panel()
        name = await self.live_form('修改房名')
        name.name._value = '週末球局'
        await name.on_submit(self.staff_click(self.host))
        self.assertEqual(self.temp.set_community_name.call_args.args[1], '週末球局')
        current = self.book.get(p['id'])
        self.assertEqual(current['community_key'], 'team-a')
        current = self.book.edit_live(current, 42, mode='Rush', missing=None, alias='週末球局')
        current = self.book.set_community(p['id'], 42, None, expected=current)
        await sync_community_rooms(self.cog, current)
        self.assertEqual(self.temp.set_community_name.call_args.args[1], '週末球局')
        name = await self.live_form('修改房名')
        name.name._value = ''
        await name.on_submit(self.staff_click(self.host))
        self.assertIsNone(self.temp.set_community_name.call_args.args[1])
        self.assertNotIn('room_alias', self.book.get(p['id']))

    async def test_limit_uses_bound_temp_room_and_existing_permissions(self):
        from cogs.tempvc import TempVC
        p = await self.open_live_panel()
        temp = self.modules['TempVC'] = object.__new__(TempVC)
        self.enterContext(patch('cogs.tempvc.is_temp_vc_id', return_value=True))
        self.room.members, self.room.user_limit = [self.host, N(id=43)], 4
        self.room.edit = AsyncMock()
        for value in ('1', '8'):
            form = await self.live_form('修改語音上限')
            form.limit._value = value
            click = self.staff_click(self.host)
            await form.on_submit(click)
            self.assertTrue(click.followup.send.call_args.kwargs['ephemeral'])
        self.room.edit.assert_awaited_once()
        self.assertEqual(self.room.edit.call_args.kwargs['user_limit'], 8)
        self.assertEqual(self.book.get(p['id']), p)
        self.host.guild_permissions = discord.Permissions.none()
        self.host.roles = []
        with patch.object(temp, 'apply_vc_limit_from_modal', AsyncMock()) as edit:
            await form.on_submit(self.staff_click(self.host))
            edit.assert_not_awaited()

    async def test_stale_form_revoked_access_wrong_room_and_ended_fail_closed(self):
        p = await self.open_live_panel()
        form = await self.live_form('修改房名')
        form.name._value = '不應生效'
        self.host.voice = N(channel=N(id=999))
        await form.on_submit(self.staff_click(self.host))
        self.host.voice = N(channel=self.room)
        with patch('features.tempvc_storage.creator_id', return_value=999):
            await form.on_submit(self.staff_click(self.host))
        with patch('cogs.squad_plans.allowed', return_value=False):
            await form.on_submit(self.staff_click(self.host))
        await form.on_submit(self.click(43))
        self.assertEqual(self.book.get(p['id']), p)
        before = self.book.act(p['id'], 45, 'join')
        await form.on_submit(self.staff_click(self.host))
        self.assertEqual(self.book.get(p['id']), before)
        details = await self.live_form('修改玩法／尚欠人數')
        ended = self.book.sync_session(p['id'], 300, p['session'], ended=True, footprint=323)
        await details.on_submit(self.staff_click(self.host))
        self.assertEqual(self.book.get(p['id']), ended)
        self.temp.set_community_name.assert_not_awaited()
        self.message.edit.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_gathering_zero_slots_no_rsvp_and_reopen(self):
        p = self.create()
        key = p['id']
        self.now += 3600
        bound = self.book.link_voice(key, 42, 300)
        for uid, count in ((42, -1), (42, 100), (44, 1)):
            with self.assertRaises(ValueError):
                self.book.edit_live(bound, uid, mode='Rush', missing=count, alias='')
        updated = self.book.edit_live(bound, 42, mode='Rush', missing=0, alias='')
        self.assertEqual((updated['voice'], updated['status']), (300, 'gathering'))
        restored = PlanBook(self.book.path, clock=lambda: self.now)
        with self.assertRaisesRegex(ValueError, '滿人'):
            restored.act(key, 43, 'join')
        restored.edit_live(updated, 42, mode='Rush', missing=None, alias='')
        self.assertEqual(restored.act(key, 43, 'join')['members'], [43])

    async def test_scheduled_edit_opened_before_voice_cannot_detach_gathering(self):
        from cogs.squad_plans import PlanForm
        before = self.create()
        form = PlanForm(self.cog, self.channel, before)
        form.mode._value = 'Rush'
        bound = self.book.link_voice(before['id'], 42, 300)
        click = self.click()
        await form.on_submit(click)
        self.assertIn('名單／房控', click.followup.send.call_args.args[0])
        self.assertEqual(self.book.get(before['id']), bound)
        self.cog.refresh.assert_not_awaited()

    async def test_waiting_for_lock_rechecks_original_message_after_revocation(self):
        p = await self.open_live_panel()
        form = await self.live_form('修改玩法／尚欠人數')
        form.mode._value = 'Rush'
        click = self.staff_click(self.host)
        async with self.cog.lock:
            self.channel.fetch_message.reset_mock()
            task = asyncio.create_task(form.on_submit(click))
            await asyncio.sleep(0)
            click.response.defer.assert_awaited_once()
            self.channel.fetch_message.assert_not_awaited()
            self.channel.fetch_message.return_value = N(author=N(id=999))
        await task
        self.channel.fetch_message.assert_awaited_once_with(222)
        self.assertEqual(self.book.get(p['id']), p)
        self.message.edit.assert_not_awaited()

    async def test_custom_threshold_and_early_event_cannot_be_triggered_by_full(self):
        from features.plan_delivery import options
        self.data.update(delivery_options=options(1, 3))
        p = self.create()
        bound = self.book.link_voice(p['id'], 42, 300)
        with self.assertRaisesRegex(ValueError, '成局門檻'):
            self.book.edit_live(bound, 42, mode='Rush', missing=0)
        self.assertEqual(self.book.get(p['id']), bound)
        bound = self.book.delivery_settings(p['id'], 42, options(1, 3, minimum=2),
                                            expected_revision=bound['revision'])
        self.now += 3600
        with self.assertRaisesRegex(ValueError, '成局門檻'):
            self.book.edit_live(bound, 42, mode='Rush', missing=0)
        self.assertEqual(self.book.get(p['id']), bound)

    async def test_legacy_mode_does_not_block_name_or_overflow_after_leave(self):
        self.data.update(mode='家庭 👨‍👩‍👧‍👦')
        p = await self.open_live_panel()
        name = await self.live_form('修改房名')
        name.name._value = '親子場'
        await name.on_submit(self.staff_click(self.host))
        saved = self.book.get(p['id'])
        self.assertEqual((saved['mode'], saved['room_alias']), (p['mode'], '親子場'))
        with self.assertRaisesRegex(ValueError, '最多再招募 98'):
            self.book.edit_live(saved, 42, mode=p['mode'], missing=99)
        self.book.edit_live(saved, 42, mode=p['mode'], missing=98)
        self.book.act(p['id'], 43, 'leave')
        form = await self.live_form('修改玩法／尚欠人數')
        self.assertEqual(form.missing.default, '99')
