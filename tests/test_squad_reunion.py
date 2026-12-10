"""Private reunion consent with synthetic Discord interactions and a temporary store."""
import asyncio
from dataclasses import replace
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import discord

import config
from cogs.squad_cards import FootprintView
from core.private_source import Source
from core.sqlite_storage import connect_sqlite
from features import squad_interest, squad_participants as store
from features.squad_reunion import tonight_end
from private_ui_fakes import attach
from quick_bar_fakes import interaction, member


class ReunionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.object(store, 'STATS_DB', Path(temp.name) / 'stats.db'))
        self.guild = N(id=config.GUILD_ID)
        self.channel = N(id=100, send=AsyncMock(), permissions_for=lambda _: discord.Permissions.all())
        self.people = {uid: member(uid, guild=self.guild) for uid in (10, 11, 12)}
        for uid, player in self.people.items():
            player.roles = [N(id=config.VERIFIED_ROLE_ID, managed=True)]
            player.display_name = f'Player {uid}'
        self.i = interaction(self.people[10], guild=self.guild, channel=self.channel)
        self.i.guild_id = self.guild.id = config.GUILD_ID
        self.i.client.user.id = self.i.message.author.id = 99
        self.i.message.embeds = [discord.Embed(title='🏁 本局已結束，下次再戰！')]
        self.i.type = discord.InteractionType.component
        self.i.message.flags = discord.MessageFlags(ephemeral=True)
        attach(self.i, self.people)
        self.source = Source(10, self.guild.id, 100, 500)
        self.peer = replace(self.source, owner=11)
        self.until = tonight_end(time.time())
        store.save(500, self.guild.id, 100, {'10':'A', '11':'B'})

    async def panel(self):
        footprint = FootprintView(None, squad_interest.topic(self.guild.id, 'Game'))
        await footprint.show_participants(self.i)
        result = self.i.followup.send.await_args.kwargs
        self.assertTrue(result['ephemeral'])
        return next((b for b in result['view'].children if b.label == '今晚再玩？'), None)

    async def open(self):
        button = await self.panel()
        await button.callback(self.i)
        self.assertTrue(self.i.response.defer.await_args.kwargs['ephemeral'])
        return self.result()['view']

    def result(self):
        reply = self.i.edit_original_response.await_args.kwargs
        self.assertEqual(reply['allowed_mentions'].to_dict(), {'parse': []})
        self.channel.send.assert_not_awaited()
        return reply

    async def test_mutual_only_withdraw_and_no_replay_after_restart(self):
        store.reunion(self.peer, self.until, change=(0, True))
        view = await self.open()
        self.assertNotIn('Player 11', self.result()['content'])
        self.assertIn('04:00', self.result()['content'])
        join = view.children[0]
        await asyncio.gather(join.callback(self.i), join.callback(self.i))
        self.assertIn('Player 11', self.result()['content'])
        self.assertNotIn('<@', self.result()['content'])
        store.initialize.__wrapped__()
        view = await self.open()
        self.assertEqual(view.children[0].label, '撤回意願')
        await view.children[0].callback(self.i)
        self.assertNotIn('Player 11', self.result()['content'])
        await join.callback(self.i)
        self.assertEqual(store.reunion(self.source, self.until), (False, 2, set()))
        self.assertEqual(store.reunion(self.peer, self.until)[2], set())

    async def test_no_button_for_guests_active_cards_or_legacy_names(self):
        self.i.user = self.people[12]
        self.assertIsNone(await self.panel())
        self.i.user = self.people[10]
        self.i.user.roles = []
        self.assertIsNone(await self.panel())
        self.i.user.roles = [N(id=config.VERIFIED_ROLE_ID, managed=True)]
        self.i.message.embeds[0].title = '組隊中'
        self.assertIsNone(await self.panel())
        store.save(500, self.guild.id, 100, {'legacy':'Player 10'})
        self.i.message.embeds[0].title = '🏁 本局已結束，下次再戰！'
        self.assertIsNone(await self.panel())

    async def test_cross_actor_public_and_revoked_access_do_not_change_state(self):
        view = await self.open()
        button = view.children[0]
        self.i.user = self.people[11]
        await button.callback(self.i)
        self.i.user = self.people[10]
        self.i.message.flags.ephemeral = False
        await button.callback(self.i)
        self.assertEqual(self.i.response.send_message.await_count, 2)
        self.i.message.flags.ephemeral = True
        self.channel.permissions_for = lambda _: discord.Permissions.none()
        await button.callback(self.i)
        self.assertIsNone(self.result()['view'])
        self.assertEqual(store.reunion(self.source, self.until), (False, 0, set()))

    async def test_lost_source_or_changed_snapshot_rejects_old_panel(self):
        view = await self.open()
        self.i.message.author.id = 88
        await view.children[0].callback(self.i)
        self.assertIsNone(self.result()['view'])
        self.i.message.author.id = 99
        store.save(500, self.guild.id, 100, {'11':'B'})
        await view.children[0].callback(self.i)
        self.assertIsNone(self.result()['view'])
        for wrong in (self.source, replace(self.peer, guild=5), replace(self.peer, channel=6),
                      replace(self.peer, message=501)):
            with self.assertRaises(ValueError):
                store.reunion(wrong, self.until, change=(0, True))

    async def test_revocation_during_lookup_and_departure_hide_match(self):
        store.reunion(self.peer, self.until, change=(0, True))
        view = await self.open()
        self.people[11].roles = []
        await view.children[0].callback(self.i)
        self.assertNotIn('Player 11', self.result()['content'])
        self.people[11].roles = self.people[10].roles
        async def withdraw(*args, **kwargs):
            store.reunion(self.peer, self.until, change=(1, False))
            return [(11,'Player 11')]
        with patch('features.squad_reunion.visible_people', side_effect=withdraw):
            await view.children[1].callback(self.i)
        self.assertNotIn('Player 11', self.result()['content'])
        store.reunion(self.peer, self.until, change=(2, True))
        del self.people[11]
        await view.children[1].callback(self.i)
        self.assertNotIn('Player 11', self.result()['content'])

    async def test_old_panel_cannot_opt_into_tomorrow(self):
        view = await self.open()
        store.reunion(self.peer, self.until, change=(0, True))
        with patch('time.time', return_value=self.until):
            await view.children[0].callback(self.i)
            self.assertIsNone(self.result()['view'])
            self.assertEqual(store.reunion(self.peer, self.until+86400), (False, 0, set()))
            with connect_sqlite(store.STATS_DB) as conn:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM squad_reunion').fetchone()[0], 0)

    async def test_idle_cleanup_at_cutoff_keeps_roster_and_does_not_poll_database_every_tick(self):
        from cogs.squad_cards import SquadCards
        bot = N(lock=asyncio.Lock(), state={}, reconcile=AsyncMock(), close_finished_notices=AsyncMock())
        store.reunion(self.source, self.until, change=(0, True))
        with patch.object(store, 'prune_reunions', wraps=store.prune_reunions) as prune:
            await SquadCards.tick.coro(bot)
            await SquadCards.tick.coro(bot)
            self.assertEqual(prune.call_count, 1)
            with patch('time.time', return_value=self.until):
                await SquadCards.tick.coro(bot)
            self.assertEqual(prune.call_count, 2)
        with connect_sqlite(store.STATS_DB) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM squad_reunion').fetchone()[0], 0)
        self.assertEqual(store.get(500, self.guild.id, 100)['names'], {'10':'A', '11':'B'})

    async def test_member_without_history_and_other_footprints_never_match(self):
        store.reunion(self.peer, self.until, change=(0, True))
        store.save(501, self.guild.id, 100, {'10':'A','11':'B'})
        self.assertEqual(store.reunion(replace(self.source, message=501), self.until, change=(0,True))[2], set())
        view = await self.open()
        self.channel.permissions_for = lambda m: discord.Permissions(view_channel=True, read_message_history=m.id==10)
        await view.children[0].callback(self.i)
        self.assertNotIn('Player 11', self.result()['content'])
        self.people[10].roles = []
        await view.children[1].callback(self.i)
        self.assertIsNone(self.result()['view'])
