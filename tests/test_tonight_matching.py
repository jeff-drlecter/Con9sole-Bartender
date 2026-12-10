"""Synthetic same-game opt-ins via tonight menu, consent and fresh source checks."""
import asyncio
from dataclasses import replace
from datetime import datetime
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace as N
import unittest
from unittest.mock import AsyncMock, patch

import discord
import config
from core.private_source import Source, SourceUnavailable
from core.sqlite_storage import connect_sqlite
from features import tonight_matching as store
from features.plan_browse_ui import browse
from features.squad_plans import HK, PlanBook, tonight_end
from features.tonight_matching_ui import open_matching
from private_ui_fakes import attach
from quick_bar_fakes import interaction, member


class MatchingStore(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.object(store, 'STATS_DB', Path(temp.name)/'stats.db'))
        self.now = datetime(2026, 12, 10, 22, tzinfo=HK).timestamp()
        self.enterContext(patch('features.tonight_matching.time.time', return_value=self.now))
        self.source = Source(10, config.GUILD_ID, 100)
        self.until = tonight_end(self.now)

    def test_mutual_same_game_channel_guild_cas_and_restart(self):
        peer = replace(self.source, owner=11)
        store.snapshot(peer, self.until, change=(0, 'Apex Legends'))
        store.snapshot(replace(peer, channel=101), self.until, change=(0, 'Apex Legends'))
        store.snapshot(replace(peer, owner=12), self.until, change=(0, 'FC27'))
        self.assertEqual(store.snapshot(self.source, self.until)['peers'], [])
        joined = store.snapshot(self.source, self.until, change=(0, 'ＡＰＥＸ  Legends'))
        self.assertEqual(joined['peers'], [11])
        self.assertEqual(joined['revision'], 1)
        store.initialize.__wrapped__()
        self.assertEqual(store.snapshot(self.source, self.until)['peers'], [11])
        withdrawn = store.snapshot(self.source, self.until, change=(1, None))
        self.assertFalse(withdrawn['enabled'])
        stale = store.snapshot(self.source, self.until, change=(0, 'Apex Legends'))
        self.assertTrue(stale['conflict'])
        self.assertFalse(stale['enabled'])
        self.assertEqual(store.snapshot(peer, self.until)['peers'], [])
        with self.assertRaises(ValueError):
            store.snapshot(replace(self.source, guild=config.GUILD_ID+1), self.until, change=(0, 'Apex'))

    def test_four_am_expiry_cleanup_and_no_replay(self):
        store.snapshot(self.source, self.until, change=(0, 'Apex'))
        with patch('features.tonight_matching.time.time', return_value=self.until):
            with self.assertRaises(ValueError):
                store.snapshot(self.source, self.until, change=(1, 'Apex'))
            row = store.snapshot(self.source, tonight_end(self.until))
            self.assertFalse(row['enabled'])
            self.assertEqual(row['revision'], 0)
            with connect_sqlite(store.STATS_DB) as conn:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM tonight_matching').fetchone()[0], 0)

    def test_bounded_pages_switch_game_and_invalid_input(self):
        store.snapshot(self.source, self.until, change=(0, 'Apex'))
        for uid in range(11, 36):
            store.snapshot(replace(self.source, owner=uid), self.until, change=(0, 'Apex'))
        first = store.snapshot(self.source, self.until)
        second = store.snapshot(self.source, self.until, page=1)
        self.assertEqual(len(first['peers']), 20)
        self.assertTrue(first['more'])
        self.assertEqual(len(second['peers']), 5)
        self.assertFalse(second['more'])
        self.assertFalse(set(first['peers']) & set(second['peers']))
        switched = store.snapshot(self.source, self.until, change=(1, 'FC27'))
        self.assertEqual(switched['peers'], [])
        for invalid in ('', '@everyone', '<@11>', 'a'*81, 'A\u200bpex'):
            with self.assertRaises(ValueError):store.game_key(invalid)
        for invalid in (-1, 50, True):
            with self.assertRaises(ValueError):store.snapshot(self.source, self.until, page=invalid)


class MatchingUI(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.object(store, 'STATS_DB', Path(temp.name)/'stats.db'))
        self.guild = N(id=config.GUILD_ID)
        self.channel = N(id=100, send=AsyncMock(), permissions_for=lambda _: discord.Permissions.all())
        self.people = {uid: member(uid, guild=self.guild) for uid in range(10, 36)}
        for uid, person in self.people.items():
            person.roles = [N(id=config.VERIFIED_ROLE_ID, managed=True)]
            person.display_name = f'Player {uid}'
        self.i = interaction(self.people[10], guild=self.guild, channel=self.channel)
        self.i.guild_id = self.guild.id = config.GUILD_ID
        self.i.type = discord.InteractionType.component
        self.i.message.flags = discord.MessageFlags(ephemeral=True)
        attach(self.i, self.people)
        self.cog = N(book=PlanBook(Path(temp.name)/'plans.json'),
                     bot=N(get_cog=lambda _: None), choose_destination=AsyncMock())
        self.source = Source(10, config.GUILD_ID, 100)
        self.until = tonight_end(time.time())

    def result(self):
        row = self.i.edit_original_response.await_args.kwargs
        self.assertEqual(row['allowed_mentions'].to_dict(), {'parse': []})
        self.channel.send.assert_not_awaited()
        return row

    async def click(self, label):
        button = next(b for b in self.result()['view'].children if b.label == label)
        self.i.response.is_done.return_value = False
        await button.callback(self.i)
        return button

    async def open(self):
        await browse(self.cog, self.i, tonight=True)
        self.assertFalse(self.i.edit_original_response.await_args.kwargs['embed'].fields)
        await self.click('登記今晚有空')

    async def propose(self, game='Apex'):
        await self.click('選擇／更改遊戲')
        modal = self.i.response.send_modal.await_args.args[0]
        modal.game._value = game
        self.i.response.is_done.return_value = False
        await modal.on_submit(self.i)
        return modal

    async def test_empty_tonight_entry_explicit_game_consent_then_mutual_names(self):
        store.snapshot(replace(self.source, owner=11), self.until, change=(0, 'Apex'))
        await self.open()
        self.assertNotIn('Player 11', self.result()['content'])
        await self.propose()
        self.assertIn('同意並登記', self.result()['content'])
        self.assertNotIn('Player 11', self.result()['content'])
        self.assertFalse(store.snapshot(self.source, self.until)['enabled'])
        await self.click('同意並登記')
        self.assertIn('Player 11', self.result()['content'])
        self.assertIn('04:00', self.result()['content'])
        self.assertNotIn('<@', self.result()['content'])
        await self.click('發起約局草稿')
        self.cog.choose_destination.assert_awaited_once_with(self.i)
        self.assertFalse(self.cog.book.all())
        old = await self.click('撤回登記')
        self.assertNotIn('Player 11', self.result()['content'])
        self.assertEqual(store.snapshot(replace(self.source, owner=11), self.until)['peers'], [])
        self.i.response.is_done.return_value = False
        await old.callback(self.i)
        self.assertFalse(store.snapshot(self.source, self.until)['enabled'])

    async def test_cross_actor_guild_channel_public_and_guest_rejected(self):
        await self.open()
        view = self.result()['view']
        for field, value in [('user', self.people[11]), ('guild_id', 1), ('channel_id', 101)]:
            original = getattr(self.i, field)
            setattr(self.i, field, value)
            self.assertFalse(await view.interaction_check(self.i))
            setattr(self.i, field, original)
        self.i.message.flags.ephemeral = False
        self.assertFalse(await view.interaction_check(self.i))
        self.i.message.flags.ephemeral = True
        self.i.user.roles = []
        await self.click('刷新')
        self.assertIsNone(self.result()['view'])
        self.assertFalse(store.snapshot(self.source, self.until)['enabled'])

    async def test_revoked_peers_departure_and_withdrawal_during_lookup_hide_names(self):
        for uid in (10, 11, 12, 13):
            store.snapshot(replace(self.source, owner=uid), self.until, change=(0, 'Apex'))
        self.people[11].roles = []
        del self.people[12]
        self.channel.permissions_for = lambda person: discord.Permissions(view_channel=person.id!=13, read_message_history=True)
        await self.open()
        self.assertNotIn('Player ', self.result()['content'])
        self.people[11].roles = self.people[10].roles
        async def withdrawn(*args, **kwargs):
            store.snapshot(replace(self.source, owner=11), self.until, change=(1, None))
            return [(11, 'Player 11')]
        with patch('features.tonight_matching_ui.visible_people', side_effect=withdrawn):
            await self.click('刷新')
        self.assertNotIn('Player 11', self.result()['content'])
        self.channel.permissions_for = lambda _: discord.Permissions.none()
        await self.click('刷新')
        self.assertIsNone(self.result()['view'])

    async def test_paging_bounded_fresh_visibility_and_stale_consent(self):
        for uid in range(10, 36):
            store.snapshot(replace(self.source, owner=uid), self.until, change=(0, 'Apex'))
        await self.open()
        self.assertIn('Player 11', self.result()['content'])
        self.assertNotIn('Player 31', self.result()['content'])
        await self.click('下一頁')
        self.assertIn('Player 31', self.result()['content'])
        self.assertNotIn('Player 11', self.result()['content'])
        await self.propose('FC27')
        agree = next(b for b in self.result()['view'].children if b.label == '同意並登記')
        store.snapshot(self.source, self.until, change=(1, None))
        self.i.response.is_done.return_value = False
        await agree.callback(self.i)
        self.assertFalse(store.snapshot(self.source, self.until)['enabled'])
        self.assertIn('未套用舊選擇', self.result()['content'])
        self.assertNotIn('Player ', self.result()['content'])

    async def test_cutoff_and_failed_reads_never_claim_no_players(self):
        await self.open()
        await self.propose()
        agree = next(b for b in self.result()['view'].children if b.label == '同意並登記')
        self.i.response.is_done.return_value = False
        with patch('features.tonight_matching_ui.time.time', return_value=self.until):
            await agree.callback(self.i)
        self.assertIsNone(self.result()['view'])
        self.assertFalse(store.snapshot(self.source, self.until)['enabled'])
        self.i.response.is_done.return_value = False
        with patch('features.tonight_matching_ui.run_stats', side_effect=OSError('unavailable')):
            await open_matching(self.cog, self.i)
        self.assertIn('這不代表沒有玩家', self.result()['content'])
        self.assertIsNone(self.result()['view'])

    async def test_revoked_before_confirm_does_not_register_and_long_names_fit(self):
        await self.open()
        await self.propose()
        self.channel.permissions_for = lambda _: discord.Permissions.none()
        await self.click('同意並登記')
        self.assertFalse(store.snapshot(self.source, self.until)['enabled'])
        self.assertIsNone(self.result()['view'])
        self.channel.permissions_for = lambda _: discord.Permissions.all()
        for uid in range(10, 36):
            self.people[uid].display_name = '@everyone **long_name**' * 100
            store.snapshot(replace(self.source, owner=uid), self.until, change=(0, 'Apex'))
        self.i.response.is_done.return_value = False
        await open_matching(self.cog, self.i)
        body = self.result()['content']
        self.assertLessEqual(len(body), 2000)
        self.assertNotIn('@everyone', body)
        self.assertNotIn('<@', body)

    async def test_game_changed_while_resolving_names_cannot_reveal_old_matches(self):
        for uid in (10, 11):
            store.snapshot(replace(self.source, owner=uid), self.until, change=(0, 'Apex'))
        async def changed(*args, **kwargs):
            store.snapshot(self.source, self.until, change=(1, 'FC27'))
            return [(11, 'Player 11')]
        with patch('features.tonight_matching_ui.visible_people', side_effect=changed):
            await self.open()
        self.assertNotIn('Player 11', self.result()['content'])
        self.assertIn('FC27', self.result()['content'])

    async def test_existing_idle_tick_prunes_at_cutoff_without_new_registration(self):
        from cogs.squad_cards import SquadCards
        from features import squad_participants
        self.enterContext(patch.object(squad_participants, 'STATS_DB', store.STATS_DB))
        store.snapshot(self.source, self.until, change=(0, 'Apex'))
        bot = N(lock=asyncio.Lock(), state={}, reconcile=AsyncMock(), close_finished_notices=AsyncMock())
        with patch.object(store, 'prune', wraps=store.prune) as prune:
            await SquadCards.tick.coro(bot)
            await SquadCards.tick.coro(bot)
            self.assertEqual(prune.call_count, 1)
            self.assertTrue(store.snapshot(self.source, self.until)['enabled'])
            with patch('time.time', return_value=self.until):
                await SquadCards.tick.coro(bot)
            self.assertEqual(prune.call_count, 2)
        with connect_sqlite(store.STATS_DB) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM tonight_matching').fetchone()[0], 0)
        self.channel.send.assert_not_awaited()
