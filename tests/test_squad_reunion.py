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
        from features import tonight_matching
        self.enterContext(patch.object(tonight_matching, 'STATS_DB', Path(temp.name) / 'stats.db'))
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

    async def test_new_ticket_preserves_private_reunion_entry_and_legacy_title_still_works(self):
        for title in ('🏁 本局已結束，下次再戰！', '🎟️ 本局紀念票 · 已結束'):
            with self.subTest(title=title):
                self.i.message.embeds[0].title = title
                view = await self.open()
                self.assertIsNotNone(view)
                self.assertNotIn('Player 11', self.result()['content'])
                self.assertEqual(store.reunion(self.source, self.until), (False, 0, set()))

    async def test_new_ticket_rebook_uses_same_game_mode_without_publishing(self):
        self.i.message.embeds[0].title = '🎟️ 本局紀念票 · 已結束'
        await self.test_rebook_enters_normal_private_preview_without_booking_or_names()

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

    async def matched(self):
        store.reunion(self.peer, self.until, change=(0, True))
        store.reunion(self.source, self.until, change=(0, True))
        view = await self.open()
        self.i.response.is_done.return_value = False
        self.i.message.embeds[0].description = '🎮 Apex Legends · PC / Ranked\n👥 累計曾到場 2 人'
        self.i.client.get_cog.return_value = N(bot=N())
        self.enterContext(patch('cogs.squad_plans.squad_channel', return_value=True))
        self.enterContext(patch('cogs.squad_plans.allowed', return_value=True))
        return next(b for b in view.children if b.label == '開再約草稿')

    async def test_rebook_enters_normal_private_preview_without_booking_or_names(self):
        button = await self.matched()
        async def checked(*args, **kwargs):
            self.assertTrue(self.i.response.is_done())
            return [(11, 'Player 11')]
        with patch('features.squad_reunion.visible_people', side_effect=checked):
            await button.callback(self.i)
        self.assertNotIn('Player 11', self.result()['content'])
        entry = self.result()['view']
        self.i.response.is_done.return_value = False
        await entry.fill.callback(self.i)
        form = self.i.response.send_modal.await_args.args[0]
        self.assertFalse(form.confirmed)
        self.assertEqual(form.party.default, '1')
        self.assertIsNone(form.game.default)
        form.start._value = '今晚22:00'
        form.party._value = '1'
        self.i.response.is_done.return_value = False
        with patch('features.plan_services.fresh_source', new=AsyncMock(return_value=(self.i.user, self.channel))), \
             patch('cogs.squad_plans.parse_start', return_value=int(time.time())+3600):
            await form.on_submit(self.i)
        from features.plan_delivery_ui import Draft
        draft = self.result()['view']
        self.assertIsInstance(draft, Draft)
        self.assertEqual(draft.data['game'], 'Apex Legends')
        self.assertEqual(draft.data['mode'], 'PC / Ranked')
        self.assertEqual(draft.data['party'], 1)
        self.assertNotIn('members', draft.data)
        self.assertNotIn('Player 11', self.result()['content'])
        self.assertEqual(store.reunion(self.source, self.until), (True, 1, {11}))

    async def test_rebook_rechecks_withdrawal_source_access_and_expiry(self):
        for failure in ('withdraw', 'permission', 'source', 'expiry', 'peer_left'):
            with self.subTest(failure=failure):
                button = await self.matched()
                self.i.response.send_modal.reset_mock()
                if failure == 'withdraw':
                    store.reunion(self.peer, self.until, change=(1, False))
                elif failure == 'permission':
                    self.channel.permissions_for = lambda _: discord.Permissions.none()
                elif failure == 'source':
                    self.i.message.author.id = 88
                elif failure == 'peer_left':
                    self.people[11].roles = []
                with patch('features.squad_reunion.time.time', return_value=self.until if failure == 'expiry' else time.time()):
                    await button.callback(self.i)
                self.assertIsNone(self.result()['view'])
                self.i.response.send_modal.assert_not_awaited()
                self.channel.permissions_for = lambda _: discord.Permissions.all()
                self.i.message.author.id = 99
                self.people[11].roles = self.people[10].roles
                # reset independent synthetic consent, without touching production data
                with connect_sqlite(store.STATS_DB) as conn:
                    conn.execute('DELETE FROM squad_reunion')

    async def test_rebook_form_rechecks_late_withdrawal_and_foreign_owner(self):
        button = await self.matched()
        await button.callback(self.i)
        entry = self.result()['view']
        self.i.response.is_done.return_value = False
        await entry.fill.callback(self.i)
        form = self.i.response.send_modal.await_args.args[0]
        store.reunion(self.peer, self.until, change=(1, False))
        self.i.response.is_done.return_value = False
        await form.on_submit(self.i)
        self.assertIsNone(self.result()['view'])
        self.i.user = self.people[11]
        self.i.response.send_message.reset_mock()
        await form.on_submit(self.i)
        self.i.response.send_message.assert_awaited_once()

    async def test_rebook_button_absent_without_mutual_consent(self):
        view = await self.open()
        self.assertNotIn('開再約草稿', [b.label for b in view.children])
        await view.children[0].callback(self.i)
        self.assertNotIn('開再約草稿', [b.label for b in self.result()['view'].children])
