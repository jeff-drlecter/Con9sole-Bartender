"""Offline command and component routing when old and public codes overlap."""
import unittest
from unittest.mock import patch

import test_community_directory as fixtures
from features.community_directory import DirectoryError


class CommunityCodeUITests(unittest.IsolatedAsyncioTestCase):
    # Reuse the real command, button and modal harness without inheriting its tests.
    interaction = fixtures.DirectoryCommandTests.interaction
    call = fixtures.DirectoryCommandTests.call
    click = fixtures.DirectoryCommandTests.click
    submit = fixtures.DirectoryCommandTests.submit

    async def asyncSetUp(self):
        await fixtures.DirectoryCommandTests.asyncSetUp(self)
        self.directory = self.cog.directory
        self.directory.save('trial-001', create=True, name='Test Alpha', game='EA SPORTS FC',
                            pic_id=200, status='open', notes='')
        self.other = self.directory.save('trial-002', create=True, name='Test Beta', game='EA SPORTS FC',
                                         pic_id=200, status='open', notes='')
        codes = {'trial-001': 'trial-003', 'trial-002': 'trial-001'}
        self.enterContext(patch.object(self.directory, 'public_code', create=True, side_effect=codes.__getitem__))

        def lookup(code):
            if code == 'trial-001':
                raise DirectoryError('代碼有重疊，請從目錄重新選擇。')
            return {'trial-003': 'trial-001'}[code]

        self.lookup = self.enterContext(patch.object(self.directory, 'lookup_key', side_effect=lookup))

    async def open_card(self, *, archived=False):
        entry = await self.call('list_cards', archived=archived)
        select = entry.followup.send.call_args.kwargs['view'].children[0]
        self.assertIn('trial-001', [option.value for option in select.options])
        select._values = ['trial-001']
        interaction = self.interaction()
        await select.callback(interaction)
        return interaction.followup.send.call_args.kwargs['view']

    def check_saved(self, interaction):
        response = interaction.followup.send.call_args
        self.assertTrue(response.kwargs['ephemeral'])
        self.assertEqual(response.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        self.assertIn('`trial-003`', response.args[0])
        self.assertNotIn('trial-001', response.args[0])
        self.assertEqual(self.directory.get('trial-002'), self.other)
        return response.kwargs['view']

    async def edit_form(self, view):
        launch = await self.click(view, '編輯公會／交接 PIC')
        form = launch.response.send_modal.call_args.args[0]
        return await self.submit(form, name='Test Alpha', game='EA SPORTS FC', notes='Changed',
                                 pic=None, status='open')

    async def test_manual_ambiguous_code_never_writes(self):
        for command, kwargs in [('edit', {'notes': 'Changed'}), ('archive', {}), ('restore', {})]:
            with self.subTest(command=command):
                if command == 'restore':
                    self.directory.save('trial-001', archived=True)
                before = self.path.read_bytes()
                reply = await self.call(command, key='trial-001', **kwargs)
                self.assertIn('重新選擇', reply.followup.send.call_args.args[0])
                self.assertEqual(self.path.read_bytes(), before)
                reply.guild.fetch_member.assert_not_awaited()

    async def test_manual_unique_code_resolves_before_writing(self):
        self.check_saved(await self.call('edit', key='trial-003', notes='Changed'))
        self.assertEqual(self.directory.get('trial-001')['notes'], 'Changed')
        self.check_saved(await self.call('archive', key='trial-003'))
        self.assertTrue(self.directory.get('trial-001')['archived'])
        self.check_saved(await self.call('restore', key='trial-003'))
        self.assertFalse(self.directory.get('trial-001')['archived'])
        self.assertEqual(self.lookup.call_count, 3)

    async def test_components_keep_original_key_through_save_reopen_and_restore(self):
        saved = self.check_saved(await self.edit_form(await self.open_card()))
        self.assertEqual(self.directory.get('trial-001')['notes'], 'Changed')
        opened = await self.click(saved, '查看公會卡')
        view = opened.followup.send.call_args.kwargs['view']
        reply = await self.click(view, '封存公會')
        self.check_saved(reply)
        message = reply.followup.send.call_args.args[0]
        self.assertIn('已封存公會', message)
        self.assertIn('/公會 列表', message)
        self.assertNotIn('/公會 還原', message)
        self.assertTrue(self.directory.get('trial-001')['archived'])
        archived = await self.open_card(archived=True)
        self.check_saved(await self.click(archived, '還原公會'))
        self.assertFalse(self.directory.get('trial-001')['archived'])
        self.lookup.assert_not_called()

    async def test_revocation_blocks_commands_and_original_controls(self):
        view = await self.open_card()
        before = self.path.read_bytes()
        self.actor = fixtures.member(verified=True)
        await self.edit_form(view)
        await self.click(view, '封存公會')
        await self.call('edit', key='trial-003', notes='Changed')
        await self.call('archive', key='trial-003')
        self.assertEqual(self.path.read_bytes(), before)
        self.actor = fixtures.member(admin=True)
        self.directory.save('trial-001', archived=True)
        archived = await self.open_card(archived=True)
        before = self.path.read_bytes()
        self.actor = fixtures.member(helper=True)
        await self.call('restore', key='trial-003')
        self.fresh_guild.fetch_member.side_effect = [fixtures.member(admin=True), self.actor]
        attempt = await self.click(archived, '還原公會')
        attempt.guild.fetch_member.assert_awaited_once_with(200)
        self.assertEqual(self.path.read_bytes(), before)
        self.lookup.assert_not_called()

    async def test_stale_controls_do_not_write(self):
        view = await self.open_card()
        self.directory.save('trial-001', notes='Newer')
        before = self.path.read_bytes()
        await self.edit_form(view)
        await self.click(view, '封存公會')
        self.assertEqual(self.path.read_bytes(), before)
        self.directory.save('trial-001', archived=True)
        archived = await self.open_card(archived=True)
        self.directory.save('trial-001', notes='Newer still')
        before = self.path.read_bytes()
        await self.click(archived, '還原公會')
        self.assertEqual(self.path.read_bytes(), before)
        self.lookup.assert_not_called()
