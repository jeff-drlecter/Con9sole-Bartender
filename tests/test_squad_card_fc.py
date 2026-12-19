"""Synthetic live card callbacks and Welcome entry; no Discord or real data."""
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import discord

from cogs.squad_cards import RecruitmentChoices, SquadCards
from features import squad_card_fc as fc, tempvc_storage
from features.plan_services import AccessError
from features.squad_plans import PLAY_STYLES


class RoomIntentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.enterContext(patch('config.GUILD_ID', 1))
        self.enterContext(patch('config.FC_WELCOME_PILOT_START', time.time() - 10, create=True))
        self.enterContext(patch('config.FC_WELCOME_PILOT_CHANNEL_ID', 30, create=True))
        self.enterContext(patch('features.tempvc_storage.STATS_DB', self.path / 'stats.sqlite3'))
        self.enterContext(patch('utils.is_temp_vc_id', return_value=True))
        self.enterContext(patch('cogs.tempvc.user_can_admin_teardown', return_value=False))
        self.enterContext(patch('cogs.squad_cards.is_admin_or_helper', return_value=False))
        tempvc_storage.init_tempvc_db()
        tempvc_storage.remember(42, 1, 5)
        self.guild = MagicMock(spec=discord.Guild)
        self.guild.id = 1
        self.voice = MagicMock(spec=discord.VoiceChannel)
        self.voice.id, self.voice.guild = 42, self.guild
        self.voice.category = N(name='EA SPORTS FC')
        self.voice.user_limit = 4
        self.owner = MagicMock(spec=discord.Member)
        self.owner.id, self.owner.bot, self.owner.guild = 5, False, self.guild
        self.owner.roles = []
        self.owner.voice.channel = self.voice
        self.owner.display_name = '合成房主'
        self.voice.members = [self.owner]
        self.voice.permissions_for.return_value = N(view_channel=True, connect=True)
        self.destination = MagicMock(spec=discord.TextChannel)
        self.destination.id, self.destination.guild = 30, self.guild
        self.destination.permissions_for.return_value = N(view_channel=True, read_message_history=True)
        self.message = N(id=99, author=N(id=9), edit=AsyncMock(), content='')
        self.destination.fetch_message = AsyncMock(return_value=self.message)
        self.destination.send = AsyncMock()
        self.guild.fetch_member = AsyncMock(return_value=self.owner)
        self.guild.fetch_roles = AsyncMock(return_value=[])
        self.guild.fetch_channel = AsyncMock(side_effect=lambda cid: self.voice if cid == 42 else self.destination)
        self.bot = MagicMock()
        self.bot.user.id = 9
        self.bot.get_cog.side_effect = lambda name: N() if name == 'TempVC' else None
        self.bot.get_channel.side_effect = lambda cid: self.voice if cid == 42 else self.destination
        self.session = dict(id='s', started=1, game='EA SPORTS FC', mode='Clubs 球會',
            destination=30, message=99, participants={}, missing=2)
        self.cog = SquadCards.__new__(SquadCards)
        self.cog.bot, self.cog.state, self.cog.lock = self.bot, {'sessions': {'42': self.session}}, asyncio.Lock()
        self.cog.path = self.path / 'cards.json'
        self.cog.render = AsyncMock(return_value=True)
        self.cog.notify_interested = AsyncMock()

    def interaction(self, owner=None):
        return N(guild_id=1, channel_id=30, guild=self.guild, user=owner or self.owner,
            response=N(defer=AsyncMock()), edit_original_response=AsyncMock())

    async def open(self):
        choices = RecruitmentChoices(self.cog, '42', self.session)
        self.addCleanup(choices.stop)
        button = next(b for b in choices.children if getattr(b, 'label', '') == '球會招募偏好 (Beta)')
        i = self.interaction()
        await button.callback(i)
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        view = i.edit_original_response.await_args.kwargs['view']
        self.addCleanup(view.stop)
        return view

    async def test_host_one_click_shared_styles_drop_in_persist_without_notify(self):
        view = await self.open()
        for style, label in PLAY_STYLES.items():
            i = self.interaction()
            await next(b for b in view.children if b.label == label).callback(i)
            self.assertEqual(self.session['play_style'], style)
            self.assertEqual(i.edit_original_response.await_args.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        for value, label in ((True, '可中途加入'), (False, '暫不接受加入'), (None, '先詢問房主')):
            await next(b for b in view.children if b.label == label).callback(self.interaction())
            self.assertIs(self.session['fc_drop_in'], value)
        restored = json.loads(self.cog.path.read_text())['sessions']['42']
        self.assertEqual(restored['play_style'], 'competitive')
        self.assertIsNone(restored['fc_drop_in'])
        self.assertTrue(all(c.kwargs == {'manual_refresh': True, 'existing_only': True}
                            for c in self.cog.render.await_args_list))
        self.cog.notify_interested.assert_not_awaited()
        self.destination.send.assert_not_awaited()

    async def test_stale_session_source_owner_presence_and_pilot_deny(self):
        for change in ('actor', 'owner', 'presence', 'session', 'ended', 'message', 'game', 'plan', 'cutoff'):
            with self.subTest(change=change):
                self.setUp()
                view = await self.open()
                i = self.interaction()
                if change == 'actor': i.user = N(id=8)
                if change == 'owner': tempvc_storage.remember(42, 1, 8)
                if change == 'presence': self.voice.members = []; self.owner.voice.channel = None
                if change == 'session': self.cog.state['sessions']['42'] = dict(self.session)
                if change == 'ended': self.session['ended'] = time.time()
                if change == 'message': self.session['message'] = 100
                if change == 'game': self.voice.category.name = 'Apex Legends'
                if change == 'plan': self.session['plan_id'] = 'p'
                with patch('config.FC_WELCOME_PILOT_START', 0 if change == 'cutoff' else time.time() - 10):
                    await next(b for b in view.children if b.label == '可中途加入').callback(i)
                self.assertNotIn('fc_drop_in', self.session)
                self.cog.render.assert_not_awaited()

    async def test_existing_card_only_render_has_counts_no_ping_notify_or_repost(self):
        self.session.update(play_style='beginner', fc_drop_in=False)
        with patch('cogs.squad_cards.run_stats', new=AsyncMock()), \
                patch('cogs.squad_cards.interest_topic', return_value=None):
            self.assertTrue(await SquadCards.render(self.cog, self.voice, self.session, existing_only=True))
            sent = self.message.edit.await_args.kwargs
            self.assertIn('暫不接受', sent['embed'].title)
            self.assertIn(PLAY_STYLES['beginner'], sent['embed'].description)
            self.assertIn('目前 1/4 人', sent['embed'].description)
            self.assertIn('房間空位 3', sent['embed'].description)
            self.assertIn('Clubs 球會', sent['embed'].description)
            self.assertEqual(sent['allowed_mentions'].to_dict(), {'parse': []})
            self.destination.fetch_message.side_effect = discord.NotFound(N(status=404, reason='missing'), 'missing')
            self.assertFalse(await SquadCards.render(self.cog, self.voice, self.session, existing_only=True))
            # A normal reconciliation after a restart must respect the deletion.
            self.assertFalse(await SquadCards.render(self.cog, self.voice, dict(self.session)))
            self.session['message'] = None
            self.assertFalse(await SquadCards.render(self.cog, self.voice, self.session, existing_only=True))
        self.cog.notify_interested.assert_not_awaited()
        self.destination.send.assert_not_awaited()

    async def test_live_query_filters_and_final_state_race(self):
        self.session['fc_drop_in'] = True
        i = self.interaction()
        with patch.object(fc, 'source', new=AsyncMock(return_value=(self.owner, self.destination))):
            checked = await fc.query_rooms(self.cog, i, self.destination)
            rows = fc.current_rooms(self.cog, checked, 30)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['url'], 'https://discord.com/channels/1/30/99')
            for field, value in (('fc_drop_in', None), ('fc_drop_in', False), ('missing', 0),
                                 ('mode', 'UT Rush'), ('ended', 1), ('destination', 31), ('message', 101)):
                old = self.session.get(field)
                self.session[field] = value
                self.assertEqual(fc.current_rooms(self.cog, checked, 30), [], field)
                self.session[field] = old
            self.voice.user_limit = 1
            self.assertEqual(fc.current_rooms(self.cog, checked, 30), [])
            self.voice.user_limit = 4
            self.voice.permissions_for.return_value.connect = False
            self.assertEqual(await fc.query_rooms(self.cog, i, self.destination), [])
        self.destination.send.assert_not_awaited()

    async def test_deleted_source_hidden_and_transient_failure_not_empty_success(self):
        self.session['fc_drop_in'] = True
        with patch.object(fc, 'source', new=AsyncMock(side_effect=AccessError('card_deleted'))):
            self.assertEqual(await fc.query_rooms(self.cog, self.interaction(), self.destination), [])
        with patch.object(fc, 'source', new=AsyncMock(side_effect=AccessError('temporary_failure'))):
            with self.assertRaises(AccessError):
                await fc.query_rooms(self.cog, self.interaction(), self.destination)
