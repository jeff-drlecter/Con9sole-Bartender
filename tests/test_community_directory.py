"""Synthetic offline interactions through real command callbacks and permissions."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord.app_commands.namespace import ResolveKey
import config
from cogs.community_directory import CommunityDirectory
from features.community_directory import Directory, DirectoryError, DirectoryUnavailable


def member(uid=100, *, verified=False, admin=False, manage=False, helper=False, bot=False):
    result = Mock(spec=discord.Member)
    result.id, result.bot, result.pending = uid, bot, False
    result.roles = ([SimpleNamespace(id=config.VERIFIED_ROLE_ID, name='Verified')] if verified else [])
    if helper:
        result.roles.append(SimpleNamespace(id=999, name=config.HELPER_ROLE_NAMES[0]))
    result.guild_permissions = SimpleNamespace(administrator=admin, manage_guild=manage)
    return result


def http_error(cls=discord.HTTPException):
    return cls(SimpleNamespace(status=404 if cls is discord.NotFound else 503, reason='synthetic'), 'synthetic')


class DirectoryCommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.scope = self.enterContext(patch('features.community_scope.directory_games',
                                             return_value=('EA SPORTS FC',)))
        self.listed_scope = self.enterContext(patch('features.community_scope.member_game_visible',
                                                    return_value=True))
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / 'directory.json'
        self.actor = member(admin=True)
        self.contact = member(200)
        self.fresh_guild = SimpleNamespace(fetch_member=AsyncMock(side_effect=lambda uid: self.actor))
        self.bot = SimpleNamespace(fetch_guild=AsyncMock(return_value=self.fresh_guild))
        self.cog = CommunityDirectory(self.bot)
        self.cog.directory = Directory(self.path, config.GUILD_ID)

    def interaction(self, *, guild_id=None):
        response = SimpleNamespace(is_done=Mock(return_value=False), send_message=AsyncMock(), send_modal=AsyncMock())
        async def defer(**kwargs):
            if kwargs:
                self.assertTrue(kwargs['ephemeral'])
            response.is_done.return_value = True
        response.defer = AsyncMock(side_effect=defer)
        return SimpleNamespace(guild_id=config.GUILD_ID if guild_id is None else guild_id,
                               guild=SimpleNamespace(fetch_member=AsyncMock(return_value=self.contact),
                                                     get_member=lambda uid: self.actor if uid == 100 else self.contact),
                               user=member(admin=True), response=response, edit_original_response=AsyncMock(),
                               followup=SimpleNamespace(send=AsyncMock()))

    async def call(self, command, interaction=None, **kwargs):
        inter = interaction or self.interaction()
        try:
            if command == 'preview':
                await self.cog.preview_card(inter, notes='', status='open', **kwargs)
            else:
                await getattr(CommunityDirectory, command).callback(self.cog, inter, **kwargs)
        except (DirectoryError, DirectoryUnavailable) as exc:
            await self.cog.cog_app_command_error(inter, exc)
        for send in [inter.response.send_message, inter.followup.send]:
            for call in send.call_args_list:
                self.assertTrue(call.kwargs['ephemeral'])
                self.assertEqual(call.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        return inter

    async def create(self, key='team-a', name='Team A', **kwargs):
        # Preserve the original allocation and legacy-key failure cases via the real confirmation.
        inter = self.interaction()
        try:
            await self.cog.preview_card(inter, name=name, game='EA SPORTS FC', pic=discord.Object(id=self.contact.id),
                                        notes=kwargs.get('notes', ''), status=kwargs.get('status', 'open'))
            view = inter.followup.send.call_args.kwargs.get('view')
            if view and any(getattr(item, 'label', '') == '確認建立' for item in view.children):
                with patch('features.community_directory.next_number', return_value=key):
                    return await self.click(view, '確認建立')
        except (DirectoryError, DirectoryUnavailable) as exc:
            await self.cog.cog_app_command_error(inter, exc)
        return inter

    async def test_shared_pic_handover_restart_clear_archive_restore(self):
        await self.create(notes='Shared public description')
        await self.create('team-b', 'Team B')
        self.assertEqual([c['pic_id'] for c in self.cog.directory.cards()], [200, 200])
        self.contact = member(300)
        await self.call('edit', key='team-a', pic=discord.Object(id=300), clear_notes=True)
        self.cog.directory = Directory(self.path, config.GUILD_ID)
        self.assertEqual(self.cog.directory.get('team-a')['pic_id'], 300)
        self.assertEqual(self.cog.directory.get('team-a')['notes'], '')
        self.assertEqual(self.cog.directory.get('team-b')['pic_id'], 200)
        await self.call('archive', key='team-a')
        self.assertEqual([c['key'] for c in self.cog.directory.cards()], ['team-b'])
        self.actor = member(verified=True)
        inter = await self.call('show', key='team-a')
        self.assertNotIn('embed', inter.followup.send.call_args.kwargs)
        self.actor = member(manage=True)
        await self.call('restore', key='team-a')
        self.assertFalse(Directory(self.path, config.GUILD_ID).get('team-a')['archived'])

    async def test_real_role_boundaries_and_fresh_roles_each_operation(self):
        await self.create()
        for actor in [member(), member(200), member(bot=True, admin=True)]:
            self.actor = actor
            for command, kwargs in [('list_cards', {}), ('show', {'key': 'team-a'})]:
                inter = await self.call(command, **kwargs)
                self.assertNotIn('embed', inter.followup.send.call_args.kwargs)
        for actor in [member(verified=True), member(200, verified=True)]:
            self.actor = actor
            inter = await self.call('list_cards')
            self.assertIn('embed', inter.followup.send.call_args.kwargs)
            before = self.path.read_bytes()
            for command, kwargs in [('preview', dict(name='Forbidden', game='EA SPORTS FC', pic=discord.Object(id=200))),
                                    ('edit', dict(key='team-a', name='Changed')),
                                    ('archive', dict(key='team-a')), ('restore', dict(key='team-a')),
                                    ('list_cards', dict(archived=True))]:
                await self.call(command, **kwargs)
                self.assertEqual(self.path.read_bytes(), before)
        self.assertGreater(self.bot.fetch_guild.await_count, 10)
        self.actor = member(manage=True)
        await self.call('edit', key='team-a', name='Allowed')
        self.assertEqual(self.cog.directory.get('team-a')['name'], 'Allowed')
        inter = self.interaction(guild_id=1)
        count = self.bot.fetch_guild.await_count
        await self.call('list_cards', inter)
        self.assertEqual(self.bot.fetch_guild.await_count, count)

    async def test_helper_create_edit_pic_and_active_views_without_verified(self):
        for actor in [member(helper=True), member(helper=True, verified=True)]:
            self.actor = actor
            key = 'verified-helper' if actor.roles[0].name == 'Verified' else 'helper'
            await self.create(key, key, notes='Original')
            for command, kwargs in [('list_cards', {}), ('show', dict(key=key))]:
                inter = await self.call(command, **kwargs)
                self.assertIn('embed', inter.followup.send.call_args.kwargs)
            self.contact = member(300)
            await self.call('edit', key=key, name=key + ' edited', game='FC27',
                            pic=discord.Object(id=300), notes='Updated', status='closed')
            card = Directory(self.path, config.GUILD_ID).get(key)
            self.assertEqual((card['name'], card['game'], card['pic_id'], card['notes'], card['status']),
                             (key + ' edited', 'FC27', 300, 'Updated', 'closed'))
            await self.call('edit', key=key, clear_notes=True)
            self.assertEqual(self.cog.directory.get(key)['notes'], '')
        # The existing central Helper role-ID path also applies when its name changes.
        self.actor = member()
        self.actor.roles = [SimpleNamespace(id=777, name='Renamed role')]
        with patch('core.permissions.HELPER_ROLE_IDS', {777}):
            await self.create('role-id', 'Role ID')
        self.assertEqual(self.cog.directory.get('role-id')['name'], 'Role ID')

    async def test_helper_cannot_archive_restore_query_or_edit_archived(self):
        await self.create(notes='Archived content')
        self.actor = member(helper=True)
        before = self.path.read_bytes()
        await self.call('archive', key='team-a')
        self.assertEqual(self.path.read_bytes(), before)
        self.actor = member(admin=True)
        await self.call('archive', key='team-a')
        before = self.path.read_bytes()
        for actor in [member(helper=True), member(helper=True, verified=True), member(200)]:
            self.actor = actor
            for command, kwargs in [('restore', dict(key='team-a')),
                                    ('list_cards', dict(archived=True)), ('show', dict(key='team-a')),
                                    ('edit', dict(key='team-a', name='Forbidden', pic=discord.Object(id=300)))]:
                inter = await self.call(command, **kwargs)
                self.assertNotIn('embed', inter.followup.send.call_args.kwargs)
                inter.guild.fetch_member.assert_not_awaited()
                self.assertEqual(self.path.read_bytes(), before)
        self.actor = member(manage=True)
        inter = await self.call('show', key='team-a')
        self.assertIn('embed', inter.followup.send.call_args.kwargs)
        inter = await self.call('list_cards', archived=True)
        self.assertEqual(len(inter.followup.send.call_args.kwargs['embed'].fields), 1)
        await self.call('edit', key='team-a', name='Admin repaired')
        await self.call('restore', key='team-a')
        self.assertEqual(self.cog.directory.get('team-a')['name'], 'Admin repaired')
        self.assertFalse(self.cog.directory.get('team-a')['archived'])

    async def test_helper_revocation_and_pic_only_cannot_write(self):
        await self.create()
        before = self.path.read_bytes()
        for command, kwargs in [('preview', dict(name='New', game='EA SPORTS FC', pic=discord.Object(id=200))),
                                ('edit', dict(key='team-a', pic=discord.Object(id=300)))]:
            self.fresh_guild.fetch_member.side_effect = [member(helper=True), member(verified=True)]
            await self.call(command, **kwargs)
            self.assertEqual(self.path.read_bytes(), before)
            self.fresh_guild.fetch_member.side_effect = lambda uid: member(200)
            await self.call(command, **kwargs)
            self.assertEqual(self.path.read_bytes(), before)
        # A stale interaction Helper role must not override REST revocation.
        inter = self.interaction()
        inter.user = member(helper=True)
        self.fresh_guild.fetch_member.side_effect = lambda uid: member(verified=True)
        await self.call('edit', inter, key='team-a', notes='Forbidden')
        self.assertEqual(self.path.read_bytes(), before)

    async def test_helper_edit_rechecks_archive_after_pic_and_final_authorization(self):
        await self.create()
        self.actor = member(helper=True)
        self.contact = member(300)
        for stage in ['pic', 'final_auth']:
            self.cog.directory.save('team-a', archived=False)
            original = self.cog.directory.get('team-a')
            inter = self.interaction()
            if stage == 'pic':
                async def pic_lookup(uid):
                    self.cog.directory.save('team-a', archived=True)
                    return member(300)
                inter.guild.fetch_member.side_effect = pic_lookup
            else:
                calls = 0
                async def final_auth(uid):
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        self.cog.directory.save('team-a', archived=True)
                    return self.actor
                self.fresh_guild.fetch_member.side_effect = final_auth
            await self.call('edit', inter, key='team-a', name='Must not save', pic=discord.Object(id=300))
            self.assertEqual(self.cog.directory.get('team-a'), dict(original, archived=True))
            self.assertNotIn('embed', inter.followup.send.call_args.kwargs)

    async def test_member_lookup_failures_and_revocation_do_not_write(self):
        await self.create()
        before = self.path.read_bytes()
        for err in [http_error(discord.NotFound), http_error()]:
            inter = self.interaction()
            inter.guild.fetch_member.side_effect = err
            await self.call('edit', inter, key='team-a', pic=discord.Object(id=300))
            self.assertEqual(self.path.read_bytes(), before)
        self.contact = member(300, bot=True)
        await self.call('edit', key='team-a', pic=discord.Object(id=300))
        self.assertEqual(self.path.read_bytes(), before)
        self.contact = member(300)
        self.fresh_guild.fetch_member.side_effect = [member(admin=True), member()]
        await self.call('edit', key='team-a', pic=discord.Object(id=300))
        self.assertEqual(self.path.read_bytes(), before)
        self.bot.fetch_guild.side_effect = http_error()
        await self.call('archive', key='team-a')
        self.assertEqual(self.path.read_bytes(), before)

    async def test_card_pic_link_no_ping_and_departure_never_deletes(self):
        await self.create(name='Team @everyone **A**', notes='Hello <@200> @here [label](https://example.com)')
        self.actor = member(verified=True)
        before = self.path.read_bytes()
        for err, text in [(None, '<@200>'), (http_error(discord.NotFound), '已離開'), (http_error(), '暫時無法確認')]:
            inter = self.interaction()
            inter.guild.fetch_member.side_effect = err
            await self.call('show', inter, key='team-a')
            embed = inter.followup.send.call_args.kwargs['embed']
            contact, notes = embed.description.split('**公開簡介**')
            self.assertIn(text, contact)
            self.assertIn('<@200>', contact)
            self.assertNotIn('@everyone', embed.title)
            self.assertNotIn('<@200>', notes)
            self.assertEqual(self.path.read_bytes(), before)

    async def test_open_card_guidance_is_private_once_and_preserves_full_notes(self):
        await self.create()
        self.actor = member(verified=True)
        for notes in ('', '**🎮**' * 140):
            with self.subTest(length=len(notes)):
                self.cog.directory.save('team-a', notes=notes)
                before = self.path.read_bytes()
                panel = self.interaction()
                await self.cog.menu_entry(panel)
                listing = panel.followup.send.await_args.kwargs
                self.assertNotIn('入會條件', str(listing['embed'].to_dict()))
                select = listing['view'].children[0]
                select._values = ['team-a']
                opened = self.interaction()
                self.fresh_guild.fetch_member.reset_mock()
                await select.callback(opened)
                opened.guild.fetch_member.assert_awaited_once_with(self.contact.id)
                self.assertEqual(self.fresh_guild.fetch_member.await_count, 2)
                reply = opened.followup.send.await_args.kwargs
                self.assertTrue(reply['ephemeral'])
                self.assertEqual(reply['allowed_mentions'].to_dict(), {'parse': []})
                description = reply['embed'].description
                overview, rendered = description.split('**公開簡介**\n')
                self.assertEqual(overview.splitlines()[:2], ['🎮 EA SPORTS FC · **招募中**', '**聯絡 PIC**　<@200>'])
                self.assertEqual(description.count('入會條件'), 1)
                self.assertIn('詢問入會條件和適合新手的場次', overview.splitlines()[2])
                self.assertIn('報名約局只限該場，不等於入會', overview.splitlines()[2])
                self.assertEqual(rendered, discord.utils.escape_markdown(notes) or '尚未填寫公開簡介。')
                self.assertLessEqual(len(description.encode('utf-16-le')) // 2, 4096)
                self.assertEqual(self.path.read_bytes(), before)

    async def test_no_join_guidance_without_active_recruitment_or_confirmed_contact(self):
        await self.create()
        self.actor = member(verified=True)
        for lookup in (member(200, bot=True), member(999), http_error(discord.NotFound), http_error()):
            inter = self.interaction()
            inter.guild.fetch_member.side_effect = [lookup]
            await self.call('show', inter, key='team-a')
            self.assertNotIn('入會條件', inter.followup.send.await_args.kwargs['embed'].description)
        self.actor = member(admin=True)
        self.cog.directory.save('team-a', archived=True)
        archived = await self.call('show', key='team-a')
        self.assertNotIn('入會條件', archived.followup.send.await_args.kwargs['embed'].description)

    async def test_revocation_during_contact_lookup_hides_entire_card(self):
        await self.create()
        self.fresh_guild.fetch_member.side_effect = [member(verified=True), member()]
        inter = await self.call('show', key='team-a')
        inter.guild.fetch_member.assert_awaited_once_with(self.contact.id)
        self.assertNotIn('embed', inter.followup.send.await_args.kwargs)
        inter.edit_original_response.assert_not_awaited()

    async def test_empty_directory_still_offers_only_return_for_verified_member(self):
        self.actor = member(verified=True)
        panel = await self.call('list_cards')
        reply = panel.followup.send.await_args.kwargs
        self.assertIn('目前沒有公會', reply['embed'].description)
        self.assertEqual([item.label for item in reply['view'].children], ['返回主選單'])
        panel.guild.fetch_member.assert_not_awaited()

    async def test_member_entry_prioritizes_game_recruitment_and_pic_before_long_notes(self):
        notes = ('**PC**／🎮' * 88)[:700]
        await self.create(notes=notes, status='closed')
        self.actor = member(verified=True)
        inter = self.interaction()
        await self.cog.menu_entry(inter)
        panel = inter.followup.send.call_args.kwargs
        lines = panel['embed'].fields[0].value.splitlines()
        self.assertIn('EA SPORTS FC', lines[0])
        self.assertIn('暫停招募', lines[0])
        self.assertEqual(lines[1], 'PIC：<@200>')
        self.assertIn('team-a', lines[2])
        select = panel['view'].children[0]
        self.assertEqual(select.options[0].description, 'EA SPORTS FC · 暫停招募')
        select._values = ['team-a']
        opened = self.interaction()
        await select.callback(opened)
        embed = opened.followup.send.call_args.kwargs['embed']
        overview, rendered_notes = embed.description.split('**公開簡介**\n')
        self.assertIn('EA SPORTS FC · **暫停招募**', overview.splitlines()[0])
        self.assertNotIn('入會條件', overview)
        self.assertIn('聯絡 PIC**　<@200>', overview.splitlines()[1])
        self.assertEqual(rendered_notes, discord.utils.escape_markdown(notes))
        self.assertGreater(len(rendered_notes), 1024)
        self.assertLessEqual(len(embed.description.encode('utf-16-le')) // 2, 4096)
        self.assertEqual(embed.fields[0].value, 'team-a')
        self.assertTrue(opened.followup.send.call_args.kwargs['ephemeral'])
        self.assertEqual(opened.followup.send.call_args.kwargs['allowed_mentions'].to_dict(), {'parse': []})

    async def test_show_and_restore_reject_concurrent_change(self):
        await self.create()
        self.actor = member(verified=True)
        inter = self.interaction()
        async def archive_during_lookup(uid):
            self.cog.directory.save('team-a', archived=True)
            return self.contact
        inter.guild.fetch_member.side_effect = archive_during_lookup
        await self.call('show', inter, key='team-a')
        self.assertNotIn('embed', inter.followup.send.call_args.kwargs)
        self.actor = member(admin=True)
        inter = self.interaction()
        async def handover_during_lookup(uid):
            self.cog.directory.save('team-a', pic_id=300)
            return self.contact
        inter.guild.fetch_member.side_effect = handover_during_lookup
        await self.call('restore', inter, key='team-a')
        self.assertTrue(self.cog.directory.get('team-a')['archived'])
        self.assertEqual(self.cog.directory.get('team-a')['pic_id'], 300)

    async def test_duplicate_names_ids_input_limits_and_pagination(self):
        await self.create()
        before = self.path.read_bytes()
        await self.create(name='Duplicate ID')
        await self.create('team-b', 'team a')
        await self.create('Bad Key', 'Bad Key')
        await self.create('team-b', 'B' * 81)
        await self.create('team-b', 'Bad\u202ename')
        await self.call('edit', key='team-a', notes='conflict', clear_notes=True)
        self.assertEqual(self.path.read_bytes(), before)
        for number in range(12):
            await self.create(f'group-{number}', f'Group {number}')
        inter = await self.call('list_cards', page=2)
        fields = inter.followup.send.call_args.kwargs['embed'].fields
        self.assertEqual(len(fields), 3)
        self.assertTrue(all('PIC：<@200>' in field.value for field in fields))
        inter.guild.fetch_member.assert_not_awaited()
        inter = await self.call('list_cards', page=3)
        self.assertNotIn('embed', inter.followup.send.call_args.kwargs)

    async def test_corrupt_incomplete_foreign_and_failed_atomic_state_preserved(self):
        await self.create()
        valid = self.path.read_bytes()
        incomplete = json.loads(valid)
        del incomplete['cards']['team-a']['notes']
        foreign = json.loads(valid)
        foreign['guild_id'] = 1
        for raw in [b'broken', b'{}', b'{"version":1,"version":2}', json.dumps(incomplete).encode(), json.dumps(foreign).encode()]:
            self.path.write_bytes(raw)
            await self.create('team-b', 'Team B')
            await self.call('list_cards')
            self.assertEqual(self.path.read_bytes(), raw)
        self.path.write_bytes(valid)
        with patch('core.json_storage.os.fsync', side_effect=OSError('synthetic failure')):
            await self.call('edit', key='team-a', name='Unsaved')
        self.assertEqual(self.path.read_bytes(), valid)
        self.assertEqual(list(self.path.parent.glob('*.tmp')), [])

    async def click(self, view, label, interaction=None):
        inter = interaction or self.interaction()
        button = next(item for item in view.children if getattr(item, 'label', None) == label)
        if await view.interaction_check(inter):
            try:
                await button.callback(inter)
            except (DirectoryError, DirectoryUnavailable) as exc:
                await view.on_error(inter, exc, button)
        return inter

    async def submit(self, form, **fields):
        inter = self.interaction()
        resolved = {}
        payload = []
        for field, value in fields.items():
            item = getattr(form, field)
            data = {'custom_id': item.custom_id, 'type': item.type.value}
            if isinstance(item, discord.ui.UserSelect):
                data['values'] = [str(value.id)] if value is not None else []
                if value is not None:
                    resolved[ResolveKey(id=str(value.id), type=6)] = value
            elif isinstance(item, discord.ui.Select):
                data['values'] = [value]
            else:
                data['value'] = value
            payload.append({'type': 18, 'component': data})
        self.assertTrue(await form.interaction_check(inter))
        form._refresh(inter, payload, resolved)
        try:
            await form.on_submit(inter)
        except (DirectoryError, DirectoryUnavailable) as exc:
            await form.on_error(inter, exc)
        response = inter.followup.send.call_args or inter.response.send_message.call_args
        self.assertTrue(response.kwargs['ephemeral'])
        self.assertEqual(response.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        return inter

    async def test_guild_commands_keep_chinese_parameters_after_reload(self):
        from discord.ext import commands
        guild = discord.Object(config.GUILD_ID)
        async with commands.Bot(command_prefix='!', intents=discord.Intents.none()) as bot:
            await bot.load_extension('cogs.community_directory')
            for phase in ['load', 'reload']:
                if phase == 'reload':
                    await bot.reload_extension('cogs.community_directory')
                self.assertIsNone(bot.tree.get_command('community', guild=guild))
                directory = bot.tree.get_command('公會', guild=guild)
                self.assertIsNone(bot.tree.get_command('公會'))
                expected = {
                    '列表': ['頁數', '已封存'], '查看': ['代碼'],
                    '建立': [],
                    '編輯': ['代碼', '名稱', '遊戲', '聯絡人', '簡介', '清空簡介', '招募狀態'],
                    '封存': ['代碼'], '還原': ['代碼'],
                }
                self.assertEqual({cmd.name for cmd in directory.commands}, set(expected))
                for cmd in directory.commands:
                    self.assertIs(cmd.binding, bot.get_cog('CommunityDirectory'))
                    self.assertEqual([p.display_name for p in cmd.parameters], expected[cmd.name])

    async def test_owner_private_selection_pagination_and_role_revocation(self):
        for index in range(12):
            await self.create(f'guild-{index:02}', f'Guild {index:02}')
        self.actor = member(verified=True)
        first = self.interaction()
        await self.cog.menu_entry(first)
        view = first.followup.send.call_args.kwargs['view']
        select = view.children[0]
        self.assertEqual(len(select.options), 10)
        self.assertFalse(any(getattr(item, 'label', '') == '建立公會卡' for item in view.children))
        stranger = self.interaction()
        stranger.user = member(999, verified=True)
        self.assertFalse(await view.interaction_check(stranger))
        self.assertTrue(stranger.response.send_message.call_args.kwargs['ephemeral'])
        page = await self.click(view, '下一頁')
        second = page.followup.send.call_args.kwargs['view']
        select = second.children[0]
        self.assertEqual([o.value for o in select.options], ['guild-10', 'guild-11'])
        select._values = ['guild-11']
        inter = self.interaction()
        await select.callback(inter)
        self.assertEqual(inter.followup.send.call_args.kwargs['embed'].title, 'Guild 11')
        self.actor = member()
        inter = self.interaction()
        await select.callback(inter)
        self.assertNotIn('embed', inter.followup.send.call_args.kwargs)
        denied = await self.click(second, '上一頁')
        self.assertNotIn('embed', denied.followup.send.call_args.kwargs)

    async def test_helper_forms_then_admin_archive_restore_after_restart(self):
        self.actor = member(helper=True)
        entry = self.interaction()
        await self.cog.menu_entry(entry)
        directory = entry.followup.send.call_args.kwargs['view']
        launch = await self.click(directory, '建立公會卡')
        launch.response.defer.assert_not_awaited()
        form = launch.response.send_modal.call_args.args[0]
        self.assertEqual(len(form.to_dict()['components']), 4)
        self.assertTrue(form.pic.required)
        stranger = self.interaction()
        stranger.user = member(321, helper=True)
        self.assertFalse(await form.interaction_check(stranger))
        fields = dict(name='Adventure', status='open', pic=self.contact, notes='Original')
        self.actor = member(verified=True)
        await self.submit(form, **fields)
        self.assertFalse(self.path.exists())
        self.actor = member(helper=True)
        preview = await self.submit(form, **fields)
        self.assertFalse(self.path.exists())
        created = await self.click(preview.followup.send.call_args.kwargs['view'], '確認建立')
        card = await self.click(created.followup.send.call_args.kwargs['view'], '查看公會卡')
        view = card.followup.send.call_args.kwargs['view']
        self.assertEqual([item.label for item in view.children], ['開主選單', '返回目錄', '編輯公會／交接 PIC', '版本與分工'])
        launch = await self.click(view, '編輯公會／交接 PIC')
        edit = launch.response.send_modal.call_args.args[0]
        self.assertEqual(len(edit.to_dict()['components']), 5)
        self.assertEqual(edit.name.default, 'Adventure')
        self.assertFalse(edit.pic.required)
        self.contact = member(301, bot=True)
        fields = dict(name='Renamed', game='FC27', notes='', pic=self.contact, status='closed')
        await self.submit(edit, **fields)
        self.assertEqual(self.cog.directory.get('ea-sports-fc-001')['name'], 'Adventure')
        self.contact = member(301)
        fields['pic'] = self.contact
        await self.submit(edit, **fields)
        self.cog = CommunityDirectory(self.bot)
        self.cog.directory = Directory(self.path, config.GUILD_ID)
        self.assertEqual(self.cog.directory.get('ea-sports-fc-001'), dict(key='ea-sports-fc-001', name='Renamed',
                         game='FC27', notes='', pic_id=301, status='closed', archived=False))
        self.actor = member(admin=True)
        card = await self.call('show', key='ea-sports-fc-001')
        view = card.followup.send.call_args.kwargs['view']
        self.actor = member(helper=True)
        await self.click(view, '封存公會')
        self.assertFalse(self.cog.directory.get('ea-sports-fc-001')['archived'])
        self.actor = member(admin=True)
        await self.click(view, '封存公會')
        self.assertTrue(self.cog.directory.get('ea-sports-fc-001')['archived'])
        entry = await self.call('list_cards')
        archived = await self.click(entry.followup.send.call_args.kwargs['view'], '已封存公會')
        select = archived.followup.send.call_args.kwargs['view'].children[0]
        self.assertEqual([o.value for o in select.options], ['ea-sports-fc-001'])
        select._values = ['ea-sports-fc-001']
        card = self.interaction()
        await select.callback(card)
        view = card.followup.send.call_args.kwargs['view']
        self.contact = member(301, bot=True)
        await self.click(view, '還原公會')
        self.assertTrue(self.cog.directory.get('ea-sports-fc-001')['archived'])
        self.contact = member(301)
        await self.click(view, '還原公會')
        self.assertFalse(self.cog.directory.get('ea-sports-fc-001')['archived'])

    async def test_stale_form_never_overwrites_new_card_or_discloses_archived_fields(self):
        await self.create(notes='Before')
        card = await self.call('show', key='team-a')
        view = card.followup.send.call_args.kwargs['view']
        launch = await self.click(view, '編輯公會／交接 PIC')
        form = launch.response.send_modal.call_args.args[0]
        self.cog.directory.save('team-a', notes='Newer')
        await self.submit(form, name='Old', game='EA SPORTS FC', notes='Before', pic=None, status='open')
        self.assertEqual(self.cog.directory.get('team-a')['notes'], 'Newer')
        self.cog.directory.save('team-a', archived=True)
        self.actor = member(helper=True)
        # Opening a modal never waits for REST or reads fields added after the viewer saw it.
        click = self.interaction()
        click.user = self.actor
        with patch.object(self.cog.directory, 'get', side_effect=AssertionError('must only use snapshot')):
            with patch.object(self.bot, 'fetch_guild', side_effect=AssertionError('modal must acknowledge first')):
                await self.click(view, '編輯公會／交接 PIC', click)
        old = click.response.send_modal.call_args.args[0]
        self.assertEqual(old.notes.default, 'Before')
        click.response.defer.assert_not_awaited()
        await self.submit(old, name='Old', game='EA SPORTS FC', notes='Before', pic=None, status='open')
        self.assertEqual(self.cog.directory.get('team-a')['notes'], 'Newer')

        self.actor = member(admin=True)
        archived = await self.call('show', key='team-a')
        archived_view = archived.followup.send.call_args.kwargs['view']
        for actor in [member(helper=True), member(verified=True), member(admin=True, bot=True)]:
            click = self.interaction()
            click.user = actor
            await self.click(archived_view, '編輯公會／交接 PIC', click)
            click.response.send_modal.assert_not_awaited()
            self.assertTrue(click.response.send_message.call_args.kwargs['ephemeral'])
        for click in [self.interaction(guild_id=1), self.interaction()]:
            if click.guild_id == config.GUILD_ID:
                click.user = member(verified=True)
            await self.click(view, '編輯公會／交接 PIC', click)
            click.response.send_modal.assert_not_awaited()
            self.assertTrue(click.response.send_message.call_args.kwargs['ephemeral'])

    async def test_directory_navigation_replaces_only_own_ephemeral_component_source(self):
        for index in range(11):
            await self.create(f'guild-{index:02}', f'Guild {index:02}')
        self.actor = member(verified=True)
        first = await self.call('list_cards')
        view = first.followup.send.call_args.kwargs['view']

        def component(*, ephemeral=True, owner=100):
            inter = self.interaction()
            inter.type = discord.InteractionType.component
            inter.message = SimpleNamespace(flags=SimpleNamespace(ephemeral=ephemeral),
                                            interaction_metadata=SimpleNamespace(user=member(owner)))
            return inter

        page = await self.click(view, '下一頁', component())
        page.response.defer.assert_awaited_once_with()
        page.followup.send.assert_not_awaited()
        edit = page.edit_original_response.call_args.kwargs
        self.assertIsNone(edit['content'])
        self.assertEqual(edit['allowed_mentions'].to_dict(), {'parse': []})
        select = edit['view'].children[0]
        self.assertEqual([o.value for o in select.options], ['guild-10'])
        select._values = ['guild-10']
        card = component()
        await select.callback(card)
        edit = card.edit_original_response.call_args.kwargs
        self.assertEqual(edit['embed'].title, 'Guild 10')
        back = await self.click(edit['view'], '返回目錄', component())
        self.assertEqual(back.edit_original_response.call_args.kwargs['embed'].title, '公會目錄 · EA SPORTS FC')

        wrong_type = component()
        wrong_type.type = discord.InteractionType.application_command
        for inter in [component(ephemeral=False), component(ephemeral=None), component(owner=999),
                      self.interaction(), wrong_type]:
            await self.click(view, '下一頁', inter)
            inter.edit_original_response.assert_not_awaited()
            inter.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            self.assertTrue(inter.followup.send.call_args.kwargs['ephemeral'])

        # A slash or registry invocation never claims a GUI source to edit.
        slash = component()
        await self.call('list_cards', slash)
        slash.edit_original_response.assert_not_awaited()
        self.assertTrue(slash.followup.send.call_args.kwargs['ephemeral'])
        self.actor = member()
        denied = await self.click(view, '下一頁', component())
        denied.edit_original_response.assert_not_awaited()
        self.assertNotIn('embed', denied.followup.send.call_args.kwargs)
        self.assertTrue(denied.followup.send.call_args.kwargs['ephemeral'])

        menu = SimpleNamespace(open_main_menu=AsyncMock())
        self.bot.get_cog = Mock(return_value=menu)
        home = await self.click(view, '返回主選單', component())
        self.bot.get_cog.assert_called_once_with('Menu')
        menu.open_main_menu.assert_awaited_once_with(home)

    async def test_create_entry_points_auto_assign_per_game_after_confirmation(self):
        import asyncio
        previews = []
        for game, name in [('EA SPORTS FC', 'FC A'), ('EA SPORTS FC', 'FC B'), ('Where Winds Meet', '燕雲')]:
            self.scope.return_value = (game,)
            command = await self.call('create')
            form = command.response.send_modal.call_args.args[0]
            self.assertIn(game, form.title)
            self.assertFalse(hasattr(form, 'key') or hasattr(form, 'game'))
            draft = await self.submit(form, name=name, notes='@everyone', pic=self.contact, status='closed')
            data = draft.followup.send.call_args.kwargs
            self.assertIn('暫停招募', data['embed'].description)
            self.assertNotIn('@everyone', data['embed'].description)
            previews.append(data['view'])
        self.assertFalse(self.path.exists())
        self.scope.return_value = ('EA SPORTS FC',)
        await self.create('ea-sports-fc-001', 'old squad')
        self.cog.directory.save('ea-sports-fc-001', archived=True)
        await asyncio.gather(*(self.click(v, '確認建立') for v in [*previews[:2], previews[0]]))
        self.assertEqual({c['key'] for c in self.cog.directory.cards()}, {'ea-sports-fc-002', 'ea-sports-fc-003'})
        self.scope.return_value = ('Where Winds Meet',)
        await self.click(previews[2], '確認建立')
        self.assertEqual(self.cog.directory.get('where-winds-meet-001')['name'], '燕雲')

    async def test_shared_choice_and_lost_scope_cancel_and_pic_change(self):
        async def draft():
            self.scope.return_value = ('EA SPORTS FC', 'Where Winds Meet')
            inter = self.interaction()
            inter.channel_id = config.DAILY_CHECKIN_CHANNEL_ID
            await self.call('create', inter)
            form = inter.response.send_modal.call_args.args[0]
            self.assertEqual(len(form.to_dict()['components']), 5)
            self.assertEqual([o.value for o in form.game.options], list(self.scope.return_value))
            self.assertFalse(any(o.default for o in form.game.options))
            fields = dict(name='New', notes='', pic=self.contact, status='open')
            omitted = await self.submit(form, **fields)
            self.assertNotIn('view', omitted.response.send_message.call_args.kwargs)
            preview = await self.submit(form, game='EA SPORTS FC', **fields)
            return preview.followup.send.call_args.kwargs['view']

        view = await draft()
        await self.click(view, '取消')
        await self.click(view, '確認建立')
        view = await draft()
        self.scope.return_value = ('Where Winds Meet',)
        await self.click(view, '確認建立')
        view = await draft()
        self.actor = member(verified=True)
        await self.click(view, '確認建立')
        self.actor = member(admin=True)
        self.contact = member(303)
        await self.click(view, '確認建立')
        self.assertFalse(self.path.exists())
        self.scope.return_value = ()
        denied = await self.call('create')
        denied.response.send_modal.assert_not_awaited()

    async def test_filter_before_paging_and_contact_await_revocation(self):
        for n in range(11):
            self.cog.directory.save(f'w{n}', create=True, name=f'A{n}', game='Where Winds Meet',
                                    status='open', notes='', pic_id=200)
        await self.create('old-fc', 'Team')
        self.actor = member(verified=True)
        reply = (await self.call('list_cards')).followup.send.call_args.kwargs
        self.assertEqual(len(reply['embed'].fields), 1)
        self.assertNotIn('Where Winds Meet', str(reply['embed'].to_dict()))
        pick = reply['view'].children[0]
        self.assertEqual([o.value for o in pick.options], ['old-fc'])
        pick._values = ['old-fc']
        inter = self.interaction()
        async def revoke(uid):
            self.scope.return_value = ()
            return self.contact
        inter.guild.fetch_member.side_effect = revoke
        with self.assertRaises(DirectoryError):
            await pick.callback(inter)
        inter.edit_original_response.assert_not_awaited()
        inter.followup.send.assert_not_awaited()
        empty = (await self.call('list_cards')).followup.send.call_args.kwargs
        self.assertEqual(len(empty['embed'].fields), 0)

    def test_preview_numbering_reserves_all_keys_without_mutating_legacy_data(self):
        from features.community_numbers import preview_numbers, PREFIXES
        cards = {'a': {'game': 'FC27'}, 'b': {'game': 'EA SPORTS FC'}, 'c': {'game': '燕雲十六聲'},
                 'old': {'game': 'unknown'}, 'ea-sports-fc-001': {'game': 'FC', 'archived': True}}
        before = json.dumps(cards)
        expected = {'a': 'ea-sports-fc-002', 'b': 'ea-sports-fc-003', 'c': 'where-winds-meet-001',
                    'old': None, 'ea-sports-fc-001': 'ea-sports-fc-001'}
        self.assertEqual(preview_numbers(cards), expected)
        self.assertEqual(preview_numbers(dict(reversed(list(cards.items())))), expected)
        self.assertEqual(json.dumps(cards), before)
        self.assertEqual(len(PREFIXES), len(set(PREFIXES.values())))
        self.assertTrue(all(len(prefix) <= 28 for prefix in PREFIXES.values()))

    async def test_duplicate_preview_links_only_visible_same_game_card(self):
        await self.create()
        async def preview():
            inter = await self.call('preview', game='EA SPORTS FC', name='team a', pic=self.contact)
            return next(item.label for item in inter.followup.send.call_args.kwargs['view'].children
                        if isinstance(item, discord.ui.Button))
        self.assertEqual(await preview(), '查看原卡')
        self.cog.directory.save('team-a', archived=True)
        self.assertEqual(await preview(), '確認建立')
        self.cog.directory.save('team-a', archived=False, game='Where Winds Meet')
        self.assertEqual(await preview(), '確認建立')

    async def test_cache_revocation_during_final_rest_response_blocks_creation(self):
        for lost in ('editor', 'contact'):
            with self.subTest(lost=lost):
                self.actor = member(helper=True)
                self.fresh_guild.fetch_member.side_effect = lambda uid: self.actor
                preview = await self.call('preview', name='test', game='EA SPORTS FC', pic=self.contact)
                view = preview.followup.send.call_args.kwargs['view']
                click = self.interaction()
                cache = {100: self.actor, 200: self.contact}
                click.guild.get_member = cache.get
                calls = 0

                async def stale_lookup(uid):
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        if lost == 'editor':
                            cache[100] = member(verified=True)
                        else:
                            cache.pop(200)
                    return self.actor

                self.fresh_guild.fetch_member.side_effect = stale_lookup
                await self.click(view, '確認建立', click)
                self.assertEqual(calls, 2)
                self.assertIn('未能確認', click.followup.send.call_args.args[0])
                self.assertFalse(self.path.exists())

    async def choose(self, view, placeholder, value, inter=None):
        inter = inter or self.interaction()
        control = next(x for x in view.children if getattr(x, 'placeholder', '') == placeholder)
        control._values = [value]
        if await view.interaction_check(inter):
            try:
                await control.callback(inter)
            except (DirectoryError, DirectoryUnavailable) as exc:
                await view.on_error(inter, exc, control)
        for send in [inter.response.send_message, inter.followup.send]:
            for sent in send.call_args_list:
                self.assertTrue(sent.kwargs['ephemeral'])
                self.assertEqual(sent.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        return inter

    async def manage(self, key='team-a', label='版本、分工與代碼'):
        result = await self.call('show', key=key)
        return await self.click(result.followup.send.call_args.kwargs['view'], label)

    async def test_edition_preview_replaces_not_mutates_and_persists_after_restart(self):
        for game, latest, older in [('EA SPORTS FC', 'FC 27', 'FC 25'), ('NBA 2K', 'NBA 2K27', 'NBA 2K26')]:
            self.scope.return_value = (game,)
            form = (await self.call('create')).response.send_modal.call_args.args[0]
            result = await self.submit(form, name=game, pic=self.contact, status='open', notes='')
            kwargs = result.followup.send.call_args.kwargs
            self.assertIn(latest, kwargs['embed'].description)
            view = kwargs['view']
            revised = await self.choose(view, '更改版本並重新預覽', older)
            panel = revised.followup.send.call_args.kwargs
            self.assertIn(older, panel['embed'].description)
            await self.click(view, '確認建立')
            self.assertFalse(self.cog.directory.cards() and self.cog.directory.cards()[-1]['game'] == game)
            await self.click(panel['view'], '確認建立')
            self.cog.directory = Directory(self.path, config.GUILD_ID)
            reply = await self.call('list_cards')
            self.assertIn(older, reply.followup.send.call_args.kwargs['embed'].fields[0].value)
        self.scope.return_value = ('Where Winds Meet',)
        result = await self.call('preview', name='燕雲', game='Where Winds Meet', pic=self.contact)
        self.assertFalse(any(isinstance(item, discord.ui.Select)
                             for item in result.followup.send.call_args.kwargs['view'].children))

    async def test_alias_requires_admin_preview_reserves_number_and_preserves_foreign_keys(self):
        await self.create()
        await self.create('ea-sports-fc-001', 'Old')
        await self.call('archive', key='ea-sports-fc-001')
        old = self.path.read_bytes()
        alias = 'ea-sports-fc-002'
        preview = await self.manage()
        self.assertIn(alias, preview.followup.send.call_args.args[0])
        view = preview.followup.send.call_args.kwargs['view']
        self.actor = member(helper=True)
        await self.click(view, '確認啟用新代碼')
        self.assertFalse(self.cog.directory.details.path.exists())
        self.actor = member(admin=True)
        await self.click(view, '確認啟用新代碼')
        self.assertEqual(old, self.path.read_bytes())
        self.cog.directory = Directory(self.path, config.GUILD_ID)
        for key in ('team-a', alias):
            reply = await self.call('show', key=key)
            self.assertEqual(reply.followup.send.call_args.kwargs['embed'].fields[0].value, alias)
        self.assertEqual(self.cog.directory.get('team-a')['key'], 'team-a')
        with self.assertRaises(DirectoryError):
            self.cog.directory.get(alias)
        card = self.cog.directory.save(None, create=True, name='New', game='FC', status='open',
                                       notes='', pic_id=200)
        self.assertEqual(card['key'], 'ea-sports-fc-003')
        await self.call('archive', key=alias)
        self.actor = member(verified=True)
        self.assertNotIn('embed', (await self.call('show', key=alias)).followup.send.call_args.kwargs)
        self.actor = member(admin=True)
        await self.call('restore', key=alias)
        self.assertFalse(self.cog.directory.get('team-a')['archived'])
        await self.call('edit', key=alias, game='Where Winds Meet')
        self.assertEqual(self.cog.directory.get('team-a')['game'], 'EA SPORTS FC')

    async def test_alias_race_and_stale_edition_or_scope_fail_closed(self):
        await self.create()
        await self.create('team-b', 'Team B')
        a, b = [(await self.manage(key)).followup.send.call_args.kwargs['view']
                for key in ('team-a', 'team-b')]
        await self.click(a, '確認啟用新代碼')
        await self.click(b, '確認啟用新代碼')
        self.assertNotIn('team-b', self.cog.directory.details.read())
        await self.choose(a, '選擇遊戲版本', 'FC 25')
        self.assertIsNone(self.cog.directory.details.read()['team-a']['edition'])
        self.scope.return_value = ()
        await self.choose(b, '選擇遊戲版本', 'FC 26')
        self.assertNotIn('team-b', self.cog.directory.details.read())
        self.scope.return_value = ('EA SPORTS FC',)
        await self.choose(b, '選擇遊戲版本', 'NBA 2K27')
        self.assertNotIn('team-b', self.cog.directory.details.read())
        await self.choose(b, '選擇遊戲版本', 'FC 26')
        self.assertEqual(self.cog.directory.details.read()['team-b']['edition'], 'FC 26')

    async def nominate(self, job='deputy', candidate=None):
        view = (await self.manage()).followup.send.call_args.kwargs['view']
        launch = await self.choose(view, '安排分工或移除列名', job)
        inter = self.interaction()
        candidate = candidate or member(300, verified=True)
        inter.guild.fetch_member.return_value = candidate
        inter.guild.get_member = {100: self.actor, candidate.id: candidate}.get
        return await self.choose(launch.followup.send.call_args.kwargs['view'],
                                 '選擇一位在服成員', candidate, inter)

    async def personal(self, uid=300):
        self.actor = member(uid, verified=True)
        inter = self.interaction()
        inter.user = self.actor
        inter.guild.get_member = {uid: self.actor, 200: self.contact}.get
        card = await self.call('show', interaction=inter, key='team-a')
        args = card.followup.send.call_args.kwargs
        self.assertFalse(any('編輯' in getattr(button, 'label', '') for button in args['view'].children))
        return args

    async def personal_click(self, view, value=None):
        inter = self.interaction()
        inter.user = self.actor
        inter.guild.get_member = {self.actor.id: self.actor}.get
        if value:
            return await self.choose(view, '選擇同意、婉拒或取消列名', value, inter)
        return await self.click(view, '我的分工', inter)

    async def test_staff_decline_accept_withdraw_no_implicit_rights_or_messages(self):
        await self.create()
        await self.nominate(candidate=member(300, bot=True))
        self.assertFalse(self.cog.directory.details.path.exists())
        for job in ('deputy', 'recruit', 'review'):
            self.actor = member(admin=True)
            await self.nominate(job)
            other = await self.personal(301)
            self.assertNotIn('<@300>', str(other['embed'].to_dict()))
            self.assertNotIn('我的分工', [x.label for x in other['view'].children])
            mine = await self.personal()
            self.assertNotIn('<@300>', str(mine['embed'].to_dict()))
            reply = await self.personal_click(mine['view'])
            consent = reply.followup.send.call_args.kwargs['view']
            await self.personal_click(consent, job)
            self.assertIn('<@300>', str((await self.personal())['embed'].to_dict()))
            await self.personal_click(consent, 'remove-' + job)
            self.assertTrue(self.cog.directory.details.read()['team-a']['jobs'][job]['accepted'])
            absent = await self.personal(301)
            self.assertNotIn('<@300>', str(absent['embed'].to_dict()))
            self.assertIn('Helper', str(absent['embed'].to_dict()))
            mine = await self.personal()
            withdraw = await self.personal_click(mine['view'])
            await self.personal_click(withdraw.followup.send.call_args.kwargs['view'], 'remove-' + job)
            self.assertEqual(self.cog.directory.details.read()['team-a']['jobs'], {})
        self.actor = member(admin=True)
        await self.nominate()
        decline = await self.personal_click((await self.personal())['view'])
        await self.personal_click(decline.followup.send.call_args.kwargs['view'], 'remove-deputy')
        self.assertEqual(self.cog.directory.details.read()['team-a']['jobs'], {})

    async def test_old_consent_does_not_transfer_after_handover_or_archive(self):
        await self.create()
        await self.nominate()
        reply = await self.personal_click((await self.personal())['view'])
        self.cog.directory.save('team-a', pic_id=400)
        self.cog.directory.save('team-a', pic_id=200)
        await self.personal_click(reply.followup.send.call_args.kwargs['view'], 'deputy')
        self.assertEqual(self.cog.directory.details.read()['team-a']['jobs'], {})
        self.actor = member(admin=True)
        await self.nominate()
        await self.call('archive', key='team-a')
        await self.call('restore', key='team-a')
        self.assertEqual(self.cog.directory.details.read()['team-a']['jobs'], {})

    async def test_invalid_metadata_never_overwrites_original_or_reuses_alias(self):
        await self.create()
        before = self.path.read_bytes()
        directory = self.cog.directory
        for bad in (b'{', b'{}', b'{"version":1,"version":2}', b'{"version":1,"guild_id":2,"details":{}}'):
            directory.details.path.write_bytes(bad)
            with self.assertRaises(DirectoryUnavailable):
                directory.save(None, create=True, game='EA SPORTS FC', name='Second', pic_id=200,
                               status='open', notes='')
            self.assertEqual(directory.details.path.read_bytes(), bad)
            self.assertEqual(before, self.path.read_bytes())

    async def test_failed_version_write_leaves_one_visible_card_and_actionable_reply(self):
        form = (await self.call('create')).response.send_modal.call_args.args[0]
        preview = await self.submit(form, name='一次', notes='', pic=self.contact, status='open')
        view = preview.followup.send.call_args.kwargs['view']
        with patch('features.community_details.atomic_write_json', side_effect=OSError):
            result = await self.click(view, '確認建立')
        self.assertIn('毋須重建', result.followup.send.call_args.args[0])
        await self.click(view, '確認建立')
        self.assertEqual(len(self.cog.directory.cards()), 1)
        self.assertEqual(self.cog.directory.details.read(), {})

    async def test_core_write_failure_preserves_previous_nomination_and_original(self):
        await self.create()
        await self.nominate()
        directory = self.cog.directory
        before = self.path.read_bytes(), directory.details.path.read_bytes()
        from core.json_storage import atomic_write_json

        def fail_primary(path, data):
            if path == self.path:
                raise OSError
            atomic_write_json(path, data)

        with patch('features.community_directory.atomic_write_json', side_effect=fail_primary):
            with self.assertRaises(DirectoryUnavailable):
                directory.save('team-a', name='changed')
        self.assertEqual(before, (self.path.read_bytes(), directory.details.path.read_bytes()))

    async def test_staff_last_await_revocation_and_concurrent_editions(self):
        import asyncio
        await self.create()
        panel = (await self.manage()).followup.send.call_args.kwargs['view']
        pending = await self.choose(panel, '安排分工或移除列名', 'deputy')
        candidate = member(400, verified=True)
        inter = self.interaction()

        async def revoke(uid):
            self.actor = member(verified=True)
            return candidate

        inter.guild.fetch_member.side_effect = revoke
        inter.guild.get_member = {100: self.actor, 400: candidate}.get
        await self.choose(pending.followup.send.call_args.kwargs['view'], '選擇一位在服成員', candidate, inter)
        self.assertFalse(self.cog.directory.details.path.exists())
        self.actor = member(admin=True)
        other = (await self.manage()).followup.send.call_args.kwargs['view']
        await asyncio.gather(self.choose(panel, '選擇遊戲版本', 'FC 25'),
                             self.choose(other, '選擇遊戲版本', 'FC 27'))
        info = self.cog.directory.details.read()['team-a']
        self.assertEqual(info['revision'], 1)
        self.assertIn(info['edition'], ('FC 25', 'FC 27'))

    async def test_archived_preview_is_private_and_never_enables_other_edits(self):
        await self.create()
        await self.call('archive', key='team-a')
        preview = await self.manage(label='預覽代碼')
        panel = preview.followup.send.call_args.kwargs['view']
        self.assertEqual([x.label for x in panel.children], ['確認啟用新代碼'])
        await self.click(panel, '確認啟用新代碼')
        archived = await self.call('list_cards', archived=True)
        self.assertIn('ea-sports-fc-001', archived.followup.send.call_args.kwargs['embed'].fields[0].value)
        self.actor = member(helper=True)
        self.assertNotIn('embed', (await self.call('show', key='ea-sports-fc-001')).followup.send.call_args.kwargs)

    async def test_final_cache_revocation_blocks_display_and_consent(self):
        await self.create()
        await self.nominate()
        mine = await self.personal()
        consent = (await self.personal_click(mine['view'])).followup.send.call_args.kwargs['view']
        inter = self.interaction()
        inter.user = self.actor
        revoked = member(300)
        inter.guild.get_member = {300: revoked}.get
        await self.choose(consent, '選擇同意、婉拒或取消列名', 'deputy', inter)
        self.assertFalse(self.cog.directory.details.read()['team-a']['jobs']['deputy']['accepted'])
        await self.personal_click(consent, 'deputy')
        self.actor = member(301, verified=True)
        for viewer, holder in [(member(301), member(300, verified=True)), (self.actor, revoked)]:
            inter = self.interaction()
            inter.user = self.actor
            inter.guild.get_member = {301: viewer, 300: holder}.get
            await self.call('show', interaction=inter, key='team-a')
            self.assertNotIn('<@300>', str(inter.followup.send.call_args.kwargs['embed'].to_dict()))

    async def test_out_of_scope_only_own_withdrawal_by_key(self):
        await self.create()
        await self.nominate()
        reply = await self.personal_click((await self.personal())['view'])
        await self.personal_click(reply.followup.send.call_args.kwargs['view'], 'deputy')
        self.actor = member(admin=True)
        await self.nominate('review')
        self.listed_scope.return_value = False
        self.assertNotIn('<@300>', str((await self.personal())['embed'].to_dict()))
        self.scope.return_value = ()
        own = await self.personal_click((await self.personal())['view'])
        panel = own.followup.send.call_args.kwargs['view']
        self.assertEqual({o.value for o in panel.children[0].options}, {'remove-review', 'remove-deputy'})
        await self.personal_click(panel, 'review')
        self.assertFalse(self.cog.directory.details.read()['team-a']['jobs']['review']['accepted'])
        await self.personal_click(panel, 'remove-deputy')
        self.assertNotIn('deputy', self.cog.directory.details.read()['team-a']['jobs'])

    async def test_legacy_game_and_explicit_edition_do_not_contradict(self):
        await self.create()
        await self.call('edit', key='team-a', game='FC27')
        panel = (await self.manage()).followup.send.call_args.kwargs['view']
        await self.choose(panel, '選擇遊戲版本', 'FC 25')
        self.assertEqual(self.cog.directory.get('team-a')['game'], 'FC27')
        listing = (await self.call('list_cards')).followup.send.call_args.kwargs
        for label in (listing['embed'].fields[0].value, listing['view'].children[0].options[0].description,
                      (await self.call('show', key='team-a')).followup.send.call_args.kwargs['embed'].description):
            self.assertIn('EA SPORTS FC · FC 25', label)
            self.assertNotIn('FC27', label)
