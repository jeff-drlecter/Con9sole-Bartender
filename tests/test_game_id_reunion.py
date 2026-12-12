"""Synthetic voice observation -> closed card -> private, pair-bound ID exchange."""
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace as N
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from cogs.squad_cards import SquadCards
from core.private_source import SourceUnavailable
from features import game_id_reunion as reunion, game_ids, squad_interest, squad_participants
from features.game_id_ui import Exchange
from quick_bar_fakes import interaction, member


class ReunionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch('config.GUILD_ID', 1))
        for module in (game_ids, squad_interest, squad_participants):
            self.enterContext(patch.object(module, 'STATS_DB', folder / 'fixture.sqlite3'))
        self.enterContext(patch.dict('os.environ', SQUAD_CARDS_PATH=str(folder / 'cards.json')))
        self.enterContext(patch.object(SquadCards, 'tick'))
        self.guild = MagicMock(spec=discord.Guild)
        self.guild.id, self.guild.unavailable = 1, False
        self.guild.fetch_roles = AsyncMock(return_value=[])
        self.voice = MagicMock(spec=discord.VoiceChannel)
        self.voice.guild, self.voice.id, self.voice.category_id = self.guild, 20, 30
        self.voice.category = N(name='EA SPORTS FC')
        self.guild.voice_channels = [self.voice]
        self.users = {uid: member(uid, bot=uid == 14, guild=self.guild) for uid in range(10, 15)}
        for uid, user in self.users.items():
            user.display_name = f'Player {uid}'
            game_ids.save(1, uid, 'ea', f'Synthetic{uid}')
        self.guild.get_member.side_effect = self.users.get
        self.guild.fetch_member = AsyncMock(side_effect=self.users.get)
        self.dest = MagicMock(spec=discord.TextChannel)
        self.dest.id, self.dest.guild = 100, self.guild
        self.dest.permissions_for.return_value = discord.Permissions(view_channel=True, read_message_history=True)
        self.guild.get_channel_or_thread.return_value = self.dest
        self.guild.fetch_channel = AsyncMock(return_value=self.dest)
        self.message = N(id=501, author=N(id=99), edit=AsyncMock())
        self.original = N(id=500, edit=AsyncMock())
        self.dest.fetch_message = AsyncMock(side_effect={500: self.original, 501: self.message}.__getitem__)
        self.dest.send = AsyncMock(return_value=self.message)
        self.bot = MagicMock()
        self.bot.get_guild.return_value = self.guild
        self.bot.is_ready.return_value = True
        self.bot.get_channel.side_effect = {100: self.dest}.get  # Temporary voice is gone on click.
        self.bot.user.id = 99
        self.cog = SquadCards(self.bot)
        self.cog.state['settings'] = dict(category=30, destination=100)
        self.session = dict(id='session', destination=100, message=500, started=time.time()-120,
                            participants={}, game='EA SPORTS FC')
        self.cog.state['sessions']['20'] = self.session

    async def close(self, *samples):
        with patch.object(self.cog, 'render', AsyncMock()), patch.object(self.cog, 'notify_interested', AsyncMock()):
            for sample in samples:
                self.voice.members = [self.users[uid] for uid in sample]
                for uid, user in self.users.items():
                    user.voice = N(channel=self.voice) if uid in sample else None
                await self.cog.reconcile()
        self.voice.members = []
        for user in self.users.values():
            user.voice = None
        self.session['empty_since'] = time.time()-31
        await self.cog.reconcile()
        self.assertFalse(self.cog.state['sessions'])
        self.dest.send.assert_awaited_once()
        result = self.dest.send.await_args.kwargs
        self.assertEqual(result['allowed_mentions'].to_dict(), {'parse': []})
        self.message.embeds, self.view = [result['embed']], result['view']
        self.addCleanup(self.view.stop)
        self.message.components = [discord.components.ActionRow(row) for row in self.view.to_components()]
        self.dest.send.reset_mock()

    def click(self, uid=10):
        i = interaction(self.users[uid], guild=self.guild, channel=self.dest)
        i.client, i.message = self.bot, self.message
        return i

    async def open(self, uid=10, view=None):
        i = self.click(uid)
        button = next(b for b in (view or self.view).children if b.custom_id == reunion.CONTROL)
        await button.callback(i)
        self.assertTrue(i.response.defer.await_args.kwargs['ephemeral'])
        result = i.edit_original_response.await_args.kwargs
        self.assertEqual(result['allowed_mentions'].to_dict(), {'parse': []})
        self.dest.send.assert_not_called()
        if result['view']:
            self.addCleanup(result['view'].stop)
        return result['view']

    async def test_real_entry_only_lists_simultaneous_teammates_and_rechecks_reciprocal_consent(self):
        await self.close([10, 11, 14], [11, 12], [13])
        self.assertTrue(self.view.is_persistent())
        self.assertIn('24 小時', self.message.embeds[0].footer.text)
        self.assertEqual([len(row.children) for row in self.message.components], [5, 4])
        first = await self.open()
        self.assertIsInstance(first, Exchange)
        picker = next(c for c in first.children if isinstance(c, discord.ui.Select) and c.row == 0)
        self.assertEqual([opt.value for opt in picker.options], ['11'])
        self.assertIsNone(await self.open(13))
        self.assertIsNone(await self.open(14))
        self.assertEqual(first.provider, 'ea')
        second = await first.ticket.for_recipient(self.click(11), 10)
        self.assertIsNot(second, first.ticket)
        self.assertEqual((first.ticket.source.owner, second.source.owner), (10, 11))
        self.assertEqual(second.scope(10), first.ticket.scope(11))
        for uid, inviter in [(10, 10), (12, 10), (11, 12)]:
            with self.assertRaises(SourceUnavailable):
                await first.ticket.for_recipient(self.click(uid), inviter)
        for actor, other in [(10, 11), (11, 10)]:
            view = await self.open(actor)
            await view.render(self.click(actor), selected_partner=other, selected_provider='ea')
            confirm = next(c for c in view.children if getattr(c, 'label', None) == '同意與這位隊友互加')
            i = self.click(actor)
            await confirm.callback(i)
            text = i.edit_original_response.await_args.kwargs['content']
            self.assertEqual('Synthetic' + str(other) in text, actor == 11)
        self.dest.send.assert_not_called()

    async def test_never_infers_overlap_from_attendance_or_room_milestone(self):
        self.session.update(qualified=time.time()-120, participants={'10': 'A', '11': 'B'})
        await self.close([10, 14], [11], [12])
        self.assertFalse(any(b.custom_id == reunion.CONTROL for b in self.view.children))
        self.assertNotIn('game_id_reunions', self.cog.state)

    async def test_expire_overlap_even_when_card_cleanup_is_pending_after_restart(self):
        ended = time.time()
        self.session.update(ended=ended, game_id_overlap=dict(voice=20, groups=[[10, 11]]))
        self.cog.state['sessions']['21'] = dict(id='active', game_id_overlap=dict(voice=21, groups=[[12, 13]]))
        self.cog.save()
        restarted = SquadCards(self.bot)
        with patch('time.time', return_value=ended + reunion.WINDOW - 1):
            reunion.prune(restarted)
            self.assertIn('game_id_overlap', restarted.state['sessions']['20'])
        with patch('time.time', return_value=ended + reunion.WINDOW):
            with patch.object(restarted, 'save', side_effect=OSError('busy')):
                with self.assertRaises(OSError):
                    reunion.prune(restarted)
            reunion.prune(restarted)
            for state in (restarted.state, SquadCards(self.bot).state):
                pending = state['sessions']['20']
                self.assertNotIn('game_id_overlap', pending)
                self.assertEqual(pending['message'], 500)
                self.assertEqual(pending['ended'], ended)
                self.assertIn('game_id_overlap', state['sessions']['21'])

    async def test_restart_and_refresh_keep_original_end_time_and_expire_open_views(self):
        await self.close([10, 11])
        first = await self.open()
        ended = self.session['ended']
        self.bot.add_view.reset_mock()
        restarted = SquadCards(self.bot)
        registered = self.bot.add_view.call_args_list[0].args[0]
        with patch('time.time', return_value=ended+reunion.WINDOW-1):
            second = await self.open(view=registered)
            self.assertEqual(second.ticket.ended, ended)
            self.assertNotEqual(second.ticket.scope(11), first.ticket.scope(11))
            await restarted.refresh_interest_cards(self.session['interest_topic'])
            self.message.edit.assert_not_awaited()
        with patch('time.time', return_value=ended+reunion.WINDOW):
            self.assertIsNone(await self.open(view=registered))
            with self.assertRaises(SourceUnavailable):
                await second.ticket.resolve(self.click(), 11)
            reunion.prune(restarted)
            self.assertFalse(restarted.state['game_id_reunions'])
            self.assertFalse(SquadCards(self.bot).state['game_id_reunions'])

    async def test_no_handle_reads_on_stale_source_forged_pair_or_lost_visibility(self):
        await self.close([10, 11], [11, 12])
        view = await self.open()
        for target, key, value in [
                (self.message.author, 'id', 123), (self.message, 'components', []),
                (self.message, 'embeds', []), (self.guild, 'unavailable', True),
                (self.dest.permissions_for, 'return_value', discord.Permissions(view_channel=True)),
                (self.users[11], 'bot', True), (self.cog, '_game_id_boot', 'reset')]:
            with self.subTest(key=key), patch.object(target, key, value), patch.object(game_ids, 'exchange') as read:
                await view.render(self.click(), selected_partner=11, selected_provider='ea')
                read.assert_not_called()
        with patch.object(game_ids, 'exchange') as read:
            await view.render(self.click(), selected_partner=12, selected_provider='ea')
            read.assert_not_called()
        with patch.object(self.guild, 'fetch_member', AsyncMock(side_effect=OSError('offline'))):
            with self.assertRaises(SourceUnavailable):
                await view.ticket.for_recipient(self.click(11), 10)
        self.cog.state['game_id_reunions'].clear()
        with self.assertRaises(SourceUnavailable):
            await view.ticket.resolve(self.click(), 11)

    async def test_footprint_dm_targets_only_overlap_and_rechecks_24_hour_boundary(self):
        await self.close([10, 11], [11, 12])
        view = await self.open()
        view.ticket.session['ended'] = time.time() - reunion.WINDOW + 60
        await view.render(self.click(), selected_partner=11, selected_provider='ea')
        invite = next(b for b in view.children if getattr(b, 'label', None) == '同意並私訊邀請')
        await invite.callback(self.click())
        self.users[11].send.assert_awaited_once()
        self.users[12].send.assert_not_called()
        sent = self.users[11].send.await_args
        self.assertNotIn('Synthetic', sent.args[0])
        invitation = sent.kwargs['view']
        self.assertIn(f'<t:{int(view.ticket.ended + reunion.WINDOW)}:R>', sent.args[0])
        self.assertGreater(invitation.expires, invitation.deadline)
        recipient = self.click(11)
        recipient.guild_id, recipient.guild = None, None
        with patch.object(reunion, 'active', return_value=False):
            await invitation.accept.callback(recipient)
        self.assertNotIn('Synthetic', recipient.edit_original_response.await_args.kwargs['content'])
        recipient = self.click(11)
        recipient.guild_id, recipient.guild = None, None
        await invitation.accept.callback(recipient)
        self.assertIn('Synthetic10', recipient.edit_original_response.await_args.kwargs['content'])
        self.dest.send.assert_not_called()

    async def test_no_live_only_code_on_closed_card(self):
        self.session['game'] = 'Helldivers 2'
        self.voice.category = N(name='Helldivers 2')
        await self.close([10, 11])
        view = await self.open()
        self.assertNotIn('hd2', view.labels)
        self.assertNotIn('hd2', view.recommendation.keys)
        await view.render(self.click(), selected_partner=11, selected_provider='hd2')
        self.assertFalse(hasattr(self.cog, '_session_friend_codes') and self.cog._session_friend_codes)
