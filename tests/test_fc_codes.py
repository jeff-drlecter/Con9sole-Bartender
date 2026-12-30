"""Offline public renumbering against synthetic clubs and immutable references."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import patch

import config
from features.community_application_ui import Admission
from features.community_details import EMPTY, proposed_number
from features.community_directory import Directory, DirectoryError
from features.community_numbers import preview_numbers
from features.share_cards import Card
from features.squad_community import matching_community
from scripts.backup_runtime import backup
import test_community_directory as commands


def code(number):
    return f'ea-sports-fc-{number:03}'


KEYS = ('1', '2', '3', code(1))
NAMES = ('Zulu', 'Yankee', 'Xray', 'Alpha')
LABEL = 'EA SPORTS FC・FC 27'


def add(directory, key, name, *, game='FC27'):
    return directory.save(key, create=True, game=game, name=name, pic_id=200, status='open', notes='')


def seed(directory):
    for key, name in zip(KEYS, NAMES):
        card = add(directory, key, name, game='EA SPORTS FC' if key == code(1) else 'FC27')
        if key == code(1):
            directory.details.change(card, EMPTY, edition='FC 27',
                                     jobs={'review': {'uid': 500, 'accepted': True}})


class Numbers(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = Directory(root / 'directory.json', config.GUILD_ID)
        seed(self.directory)

    def test_no_migration_reopen_and_foreign_keys(self):
        d = self.directory
        files = (d.path, d.details.path)
        before = [path.read_bytes() for path in files]
        snapshot, _ = backup(d.path.parent, 'b' * 40, environ={})
        d = Directory(snapshot / 'stores' / d.path.name, config.GUILD_ID)
        cog = N(directory=d)
        bot = N(get_cog=lambda name: cog)
        self.assertEqual([c['name'] for c in d.cards()], list(NAMES))
        self.assertEqual(preview_numbers(d._load()['cards']), dict(zip(KEYS, map(code, range(1, 5)))))
        for n, key in enumerate(KEYS, 1):
            card = d.get(key)
            self.assertEqual(d.public_code(key), code(n))
            self.assertEqual(card['pic_id'], 200)
            self.assertEqual(matching_community(bot, key, 'EA SPORTS FC'), card)
            if n < 4:
                self.assertEqual(d.lookup_key(key), key)
            if n != 1:
                self.assertEqual(d.lookup_key(code(n)), key)
            self.assertIsNone(proposed_number(card, d._load()['cards'], d.details.read()))
        with self.assertRaises(DirectoryError):
            d.lookup_key(code(1))
        info = d.details.read()[code(1)]
        request = Admission(cog, d.get(code(1)), info, 900, 'fixture', 500)
        self.assertEqual(request.team, (config.GUILD_ID, code(1), 1))
        self.assertEqual(info['jobs']['review']['uid'], 500)
        self.assertIn(code(4), request.title)
        self.assertIn(LABEL, request.title)
        self.assertEqual([path.read_bytes() for path in files], before)
        self.assertEqual([path.read_bytes() for path in (d.path, d.details.path)], before)

    def test_reserves_all_four_even_after_archive_or_rename(self):
        d = self.directory
        d.save('2', archived=True)
        d.save('1', name='Omega')
        self.assertEqual(d.public_code('2'), code(2))
        self.assertEqual(d.public_code('1'), code(1))
        self.assertEqual(add(d, None, 'Fifth')['key'], code(5))
        self.assertEqual(add(d, None, 'Another', game='TFT')['key'], 'tft-001')
        with self.assertRaises(DirectoryError):
            add(d, code(3), 'Duplicate')
        with self.assertRaises(DirectoryError):
            d.save('2', game='TFT')
        legacy = add(d, 'later', 'Legacy')
        self.assertEqual(proposed_number(legacy, d._load()['cards'], d.details.read()), code(6))

    def test_no_partial_or_wrong_game_takeover(self):
        cards = self.directory._load()['cards']
        del cards['2']
        self.assertEqual(preview_numbers(cards)[code(1)], code(1))
        cards['2'] = dict(cards['1'], key='2', game='TFT')
        self.assertEqual(preview_numbers(cards)[code(1)], code(1))
        cards['2']['game'] = 'FC27'
        cards[code(4)] = dict(cards['1'], key=code(4), archived=True)
        with self.assertRaises(DirectoryError):
            preview_numbers(cards)


class PrivateUI(unittest.IsolatedAsyncioTestCase):
    interaction = commands.DirectoryCommandTests.interaction
    call = commands.DirectoryCommandTests.call
    click = commands.DirectoryCommandTests.click

    async def asyncSetUp(self):
        await commands.DirectoryCommandTests.asyncSetUp(self)
        seed(self.cog.directory)

    async def test_list_detail_signed_in_share_and_manual_reselection(self):
        for shared in (False, True):
            i = self.interaction()
            i.channel_id = config.DAILY_CHECKIN_CHANNEL_ID
            with patch('features.share_directory.require_fc'):
                await self.cog.render_directory(i, shared_fc=shared)
            reply = i.followup.send.await_args.kwargs
            self.assertTrue(reply['ephemeral'])
            options = reply['view'].children[0].options
            self.assertEqual([o.value for o in options], list(KEYS))
            for n, (field, option) in enumerate(zip(reply['embed'].fields, options), 1):
                self.assertIn(NAMES[n - 1], field.name)
                self.assertIn(code(n), field.value)
                self.assertIn(LABEL, field.value)
                self.assertIn(LABEL, option.description)
        ambiguous = await self.call('show', key=code(1))
        self.assertNotIn('embed', ambiguous.followup.send.await_args.kwargs)
        self.assertIn('/公會 列表', ambiguous.followup.send.await_args.args[0])
        for key, expected in [('1', 1), (code(2), 2), (code(3), 3), (code(4), 4)]:
            opened = await self.call('show', key=key)
            card = opened.followup.send.await_args.kwargs['embed']
            self.assertEqual(card.title, NAMES[expected - 1])
            self.assertIn(LABEL, card.description)
            self.assertIn(code(expected), card.fields[0].value)
        for kind in ('clubs', 'tools'):
            embed = Card('fc', kind).embed()
            self.assertIn(LABEL, embed.description)
            for private_value in (*NAMES, 'PIC', code(1)):
                self.assertNotIn(private_value, str(embed.to_dict()))

    async def test_ambiguous_manual_write_rejected_original_card_still_targets_fourth(self):
        directory = self.cog.directory
        original = directory.get('1')
        before = directory.path.read_bytes()
        denied = await self.call('archive', key=code(1))
        self.assertIn('重新選擇', denied.followup.send.await_args.args[0])
        self.assertEqual(directory.path.read_bytes(), before)
        opened = await self.call('show', key=code(4))
        view = opened.followup.send.await_args.kwargs['view']
        with patch('features.community_applications.invalidate'):
            updated = await self.click(view, '封存公會')
        self.assertIn(code(4), updated.followup.send.await_args.args[0])
        self.assertTrue(directory.get(code(1))['archived'])
        self.assertEqual(directory.get('1'), original)
        self.assertEqual(directory.public_code(code(1)), code(4))
        self.assertEqual(add(directory, None, 'New Club')['key'], code(5))
