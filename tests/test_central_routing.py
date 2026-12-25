"""Play the existing chat, plan and room entry points against a shared layout."""
import json
import unittest
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import config
from cogs.squad_plans import game_hint, prepare_plan_voice, same_chat_destination, squad_channel
from features.central_layout import Game, Layout, layout_for, production_layout
from features.game_routing import central_destination, paired_voice, route_table, voice_destination
from features.plan_delivery import same_audience
from features.squad_chat_prompt import configured_game
from features.squad_game_chat import GAME_CHATS, SPORTS, chat_identity, pinned_chat
from features.squad_notify_confirm import requires_confirmation

LAYOUT = Layout(810, 811, 812, tuple(
    Game(cid, 100+i, 200+i, title, route, title)
    for i, (cid, (route, _, title)) in enumerate(GAME_CHATS.items())))
FC, NBA = (game for game in LAYOUT.games if game.chat_id in SPORTS)


class CentralRoutes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.guild = NS(id=config.GUILD_ID)
        self.cache = {}
        self.guild.get_channel = self.cache.get
        self.enterContext(patch('features.central_layout.PRODUCTION', LAYOUT))
        self.routes = {str(g.route_id): g.chat_id for g in LAYOUT.games}
        self.cards = NS(state={'settings': {'routes': self.routes}})
        self.temp = NS(room_for_plan=AsyncMock())
        bot = NS(get_cog={'SquadCards': self.cards, 'TempVC': self.temp}.get)
        self.cog = NS(bot=bot, book=NS(clock=lambda: 10), refresh=AsyncMock())
        for game in LAYOUT.games:
            chat = MagicMock(spec=discord.TextChannel)
            chat.id, chat.guild, chat.name = game.chat_id, self.guild, '任意改名'
            chat.category_id, chat.type = LAYOUT.chat_category_id, discord.ChannelType.text
            chat.category = NS(id=chat.category_id, name='聊天組隊')
            self.cache[game.chat_id] = chat
        self.chat = self.cache[FC.chat_id]

    def test_only_explicit_complete_bindings_can_activate(self):
        self.assertIsNone(production_layout(''))
        rows = [[g.chat_id, g.hub_id, g.role_id, g.legacy_title] for g in LAYOUT.games]
        data = [config.GUILD_ID, 810, 811, 812, rows]
        self.assertEqual(production_layout(json.dumps(data)), LAYOUT)
        for bad in ([], [1, *data[1:]], [*data[:4], []], [*data[:4], [[42, 100, 220]]],
                    [*data[:4], [rows[0], rows[0]]], [*data[:4], [[FC.chat_id, 100, True]]],
                    [config.GUILD_ID, FC.route_id, 811, 812, rows]):
            with self.assertRaises(ValueError):
                production_layout(json.dumps(bad))

    def test_eleven_game_channels_mixed_cutover_and_revert(self):
        for game in LAYOUT.games:
            chat = self.cache[game.chat_id]
            with self.subTest(game=game.label):
                self.assertTrue(squad_channel(chat, self.cog))
                self.assertEqual(configured_game(self.cog, chat), game.label)
                self.assertEqual(game_hint(chat), game.label)
                self.assertEqual(central_destination(chat, self.routes), game)
                self.assertTrue(pinned_chat(chat, GAME_CHATS[chat.id][1]))
                self.assertTrue(same_chat_destination(self.cog, chat_identity(chat), chat))
                initial = chat_identity(chat)
                chat.category_id = game.route_id
                chat.category = NS(id=game.route_id, name=game.label)
                self.assertFalse(same_chat_destination(self.cog, initial, chat))
                self.assertEqual(configured_game(self.cog, chat), game.label)
                self.assertIsNone(central_destination(chat, self.routes))

    def test_snapshot_does_not_override_changed_cache(self):
        from copy import copy
        snapshot = copy(self.chat)
        initial = chat_identity(snapshot)
        self.chat.category_id = 99
        for guild in (None, self.guild):
            self.assertFalse(same_chat_destination(self.cog, initial, snapshot, scheduled_guild=guild))

    def test_legacy_snapshot_stops_once_cached_chat_moves(self):
        from copy import copy
        snapshot = copy(self.chat)
        snapshot.category_id = FC.route_id
        snapshot.category = NS(id=FC.route_id, name=FC.label)
        initial = chat_identity(snapshot)
        self.assertTrue(pinned_chat(snapshot))
        for guild in (None, self.guild):
            self.assertFalse(same_chat_destination(self.cog, initial, snapshot, scheduled_guild=guild))

    def test_subscription_keeps_original_title(self):
        from cogs.squad_cards import interest_topic
        game = next(g for g in LAYOUT.games if g.label == 'Apex Legends')
        room = self.voice()
        room.category = NS(name='EA Apex Legends')
        room.category_id = 99
        before = interest_topic(room, {})
        room.category_id = LAYOUT.active_category_id
        room.category = NS(name='進行中')
        with patch('features.central_voice.room_game', return_value=replace(game, legacy_title='EA Apex Legends')):
            self.assertEqual(interest_topic(room, {}), before)

    def test_sports_remain_independent_and_require_live_route(self):
        self.routes.pop(str(FC.route_id))
        self.assertFalse(squad_channel(self.chat, self.cog))
        self.assertEqual(configured_game(self.cog, self.cache[NBA.chat_id]), 'NBA 2K')
        self.routes[str(FC.route_id)] = NBA.chat_id
        self.assertFalse(configured_game(self.cog, self.cache[NBA.chat_id]))
        self.assertFalse(configured_game(self.cog, self.chat))
        self.routes[str(FC.route_id)] = FC.chat_id
        self.routes[str(LAYOUT.chat_category_id)] = NBA.chat_id
        self.assertFalse(squad_channel(self.chat, self.cog))
        self.assertIsNone(central_destination(self.chat, self.routes))

    def test_scope_conflict_unknown_chat_and_stale_position(self):
        self.assertIsNone(layout_for(NS(id=33)))
        with patch('features.central_layout.PRODUCTION', None):
            self.assertFalse(pinned_chat(self.chat))
        with patch.object(self.chat, 'category', NS(id=810, name='封存')):
            self.assertFalse(pinned_chat(self.chat))
        with patch.object(self.chat, 'category_id', 999):
            self.assertFalse(pinned_chat(self.chat))
        with patch.object(self.chat, 'guild', NS(id=42)):
            self.assertFalse(pinned_chat(self.chat))
        with patch.object(self.chat, 'id', 33):
            for name in ('fc-吹水組隊', '公海吹水', 'fc-聊天組隊'):
                self.chat.name = name
                self.assertFalse(squad_channel(self.chat, self.cog))
                self.assertFalse(configured_game(self.cog, self.chat))
        with self.assertRaises(ValueError):
            replace(LAYOUT, games=(FC, replace(NBA, role_id=FC.role_id)))
        self.assertIsNone(central_destination(self.chat, route_table(dict(
            routes=self.routes, category=FC.route_id, destination=NBA.chat_id))))

    def voice(self, cid=505):
        room = MagicMock(spec=discord.VoiceChannel)
        room.id, room.guild, room.category_id = cid, self.guild, LAYOUT.active_category_id
        room.category = NS(id=room.category_id, name='進行中')
        self.cache[cid] = room
        return room

    def test_cross_game_rooms_and_fc_silence(self):
        voice = self.voice()
        with patch('features.central_voice.room_game', return_value=FC):
            self.assertEqual(voice_destination(voice, self.routes), FC.chat_id)
            self.assertTrue(requires_confirmation(voice, {}))
            self.assertTrue(paired_voice(self.chat, voice))
            self.assertFalse(paired_voice(self.cache[NBA.chat_id], voice))
            self.routes[str(FC.route_id)] = NBA.chat_id
            self.assertIsNone(voice_destination(voice, self.routes))
        with patch('features.central_voice.room_game', return_value=None):
            self.assertIsNone(voice_destination(voice, self.routes))
            self.assertFalse(paired_voice(self.chat, voice))
        voice.category_id = FC.route_id
        self.routes[str(FC.route_id)] = FC.chat_id
        self.assertIsNone(voice_destination(voice, self.routes))

    async def test_notification_rechecks_before_reservation_and_retry_send(self):
        from cogs.squad_cards import SquadCards
        from features import squad_interest
        voice = self.voice()
        voice.members = [NS(id=7, bot=False)]
        chat = self.cache[NBA.chat_id]
        chat.send = AsyncMock()
        self.guild.fetch_member = AsyncMock(return_value=NS(id=8, bot=False))
        self.guild.get_member = lambda _: NS(id=8, bot=False)
        session = dict(id='s', message=9, destination=chat.id)
        cog = NS(bot=NS(get_channel=self.cache.get), state=self.cards.state, interest_baseline=set())
        for boundary, retry in ((squad_interest.remember, None), (squad_interest.delivery_users, 0)):
            calls = []
            voice.category_id = LAYOUT.active_category_id

            async def stats(fn, *args, **kwargs):
                calls.append(fn)
                if fn == boundary:
                    voice.category_id = 999
                return {squad_interest.members: [8], squad_interest.pending_deliveries: [(0, [8])],
                        squad_interest.claim_delivery: 1, squad_interest.delivery_users: [8]}.get(fn)

            with (patch('features.central_voice.room_game', return_value=NBA),
                  patch('features.central_voice.entry_game', return_value=NBA),
                  patch('cogs.squad_cards.run_stats', side_effect=stats)):
                await SquadCards._notify_interested_locked(cog, voice, session, retry_batch=retry)
                self.assertIn(boundary, calls)
                self.assertNotIn(squad_interest.reserve, calls)
                if retry is not None:
                    self.assertIn(squad_interest.finish_delivery, calls)
                chat.send.assert_not_awaited()

    def test_event_never_expands_audience(self):
        voice = self.voice()
        voice._overwrites = []
        self.chat._overwrites = [NS(id=20, type=0, deny=discord.Permissions.view_channel.flag, allow=0)]
        with patch('features.central_voice.room_game', return_value=FC):
            self.assertFalse(same_audience(self.chat, voice))
            voice._overwrites = list(self.chat._overwrites)
            self.assertTrue(same_audience(self.chat, voice))
        with patch('features.central_voice.room_game', return_value=NBA):
            self.assertFalse(same_audience(self.chat, voice))

    async def test_assembly_rechecks_after_open_and_before_returning_link(self):
        voice = self.voice()
        plan = dict(id='p', channel=FC.chat_id, owner=7, status='open', guild=self.guild.id, start=10)
        interaction = NS(channel=self.chat, user=NS(id=7), guild=self.guild)
        self.guild.get_member = lambda _: interaction.user
        self.enterContext(patch('features.central_voice.entry_game', return_value=FC))
        self.enterContext(patch('features.central_voice.can_join', return_value=True))
        self.temp.room_for_plan.return_value = voice
        self.cog.book.link_voice = MagicMock(return_value={**plan, 'voice': voice.id})
        with (patch('features.central_voice.room_game', return_value=FC) as identity,
              patch('cogs.squad_plans.update_room_panels'),
              patch('cogs.squad_plans.sync_community_rooms', new=AsyncMock(return_value=True))):
            msg = await prepare_plan_voice(self.cog, interaction, plan)
            self.assertIn(f"/{voice.id}", msg)
            identity.return_value = NBA
            with self.assertRaises(ValueError):
                await prepare_plan_voice(self.cog, interaction, {**plan, 'voice': voice.id})
            identity.return_value = FC
            self.cog.refresh.side_effect = lambda _: self.routes.clear()
            with self.assertRaises(ValueError):
                await prepare_plan_voice(self.cog, interaction, {**plan, 'voice': voice.id})
            with self.assertRaises(ValueError):
                await prepare_plan_voice(self.cog, interaction, plan)
            self.temp.room_for_plan.assert_awaited_once()
