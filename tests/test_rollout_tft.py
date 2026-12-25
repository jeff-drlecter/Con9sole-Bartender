"""Replay the real channel layout using only synthetic guilds and test members."""
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace as NS

import discord
import config
from cogs.tempvc import user_can_run_tempvc
from features.central_layout import production_layout
from features.central_voice import room_game, entry_game
from features.game_routing import voice_destination
from features.squad_chat_prompt import configured_game
import test_central_voice as fixtures


class Pilot(unittest.IsolatedAsyncioTestCase):
    # Register all SDK patches on this runner's own cleanup stack.
    create_payload = fixtures.CentralVoiceTests.create_payload
    interaction = fixtures.CentralVoiceTests.interaction

    def setUp(self):
        raw = tomllib.loads((Path(__file__).resolve().parents[1] / 'fly.toml').read_text())
        self.layout = layout = production_layout(raw['env']['CENTRAL_GAME_LAYOUT'])
        self.game = game = next(g for g in layout.games if g.chat_id == 1580883346966183936)
        self.assertEqual((game.hub_id, game.role_id, game.route_id, game.legacy_title),
                         (1580883426431606895, 1580883274400665730, 1580883344453931161, '♟️｜聯盟戰棋 TFT'))
        self.assertEqual((layout.chat_category_id, layout.hub_category_id, layout.active_category_id),
                         (1585962013438251098, 1585962059668000938, 1585961883704229969))
        fixtures.CentralVoiceTests.setUp(self)
        self.enterContext(patch('features.central_layout.PRODUCTION', layout))
        guild = self.guild
        bot_role = 1417493340819292360
        for row in [dict(id=bot_role, name='bot', managed=True, tags={'bot_id': str(guild.me.id)}),
                    dict(id=game.role_id, name='TFT')]:
            guild._roles[row['id']] = discord.Role(guild=guild, state=self.state, data=row)
        guild.me._roles.append(bot_role)
        self.user._roles.append(game.role_id)
        for cid, name in [(game.route_id, game.legacy_title), (layout.chat_category_id, '💬｜聊天組隊'),
                          (layout.hub_category_id, '開個 Call'), (layout.active_category_id, '🟢｜進行中')]:
            guild._add_channel(discord.CategoryChannel(guild=guild, state=self.state,
                data={**fixtures.channel(cid, 4), 'name': name}))
        allow = dict(view_channel=True, send_messages=True, send_messages_in_threads=True,
                     read_message_history=True, connect=True, speak=True)
        grants = [fixtures.grant(config.GUILD_ID, view_channel=False),
                  fixtures.grant(game.role_id, **allow), fixtures.grant(bot_role, **allow)]
        self.grants = grants
        self.chat = discord.TextChannel(guild=guild, state=self.state,
            data=fixtures.channel(game.chat_id, 0, game.route_id, grants))
        self.hub = discord.VoiceChannel(guild=guild, state=self.state,
            data=fixtures.channel(game.hub_id, 2, game.route_id, grants))
        self.hub.name = config.TEMP_VC_HUB_NAME
        guild._add_channel(self.chat)
        guild._add_channel(self.hub)

    async def test_before_partial_complete_and_rollback(self):
        i = self.interaction(self.game)
        self.assertTrue(user_can_run_tempvc(i))
        self.hub.category_id = self.layout.hub_category_id
        self.assertFalse(user_can_run_tempvc(i))
        self.assertIsNone(entry_game(self.hub, i.user))
        self.chat.category_id = self.layout.chat_category_id
        self.assertTrue(user_can_run_tempvc(i))
        self.assertFalse(user_can_run_tempvc(self.interaction(self.game, uid=8)))
        self.assertFalse(self.hub.permissions_for(self.guild.get_member(8)).view_channel)
        self.hub.category_id = self.game.route_id
        self.assertFalse(user_can_run_tempvc(i))
        self.chat.category_id = self.game.route_id
        self.assertTrue(user_can_run_tempvc(i))
        self.create.assert_not_awaited()

    async def test_drift_in_any_of_the_three_overwrites_stops_opening(self):
        self.hub.category_id = self.layout.hub_category_id
        self.chat.category_id = self.layout.chat_category_id
        public, game, bot = self.grants
        manage = discord.Permissions.manage_channels.flag
        personal = dict(fixtures.grant(self.guild.me.id, view_channel=False, connect=False), type=1)
        for grants in (
            [public, game],
            [public, game, bot, personal],
            [public, game, bot, dict(personal, allow=manage, deny=0)],
            [dict(public, allow=manage), game, bot],
            [public, dict(game, allow=game['allow'] | manage), bot],
            [public, dict(game, allow=game['allow'] | (1 << 60)), bot],
            [public, dict(game, deny=discord.Permissions.send_messages.flag), bot],
            [public, game, dict(bot, allow=bot['allow'] | manage)],
            [public, game, dict(bot, type=1)],
        ):
            with self.subTest(grants=grants):
                self.hub._fill_overwrites(dict(permission_overwrites=grants))
                self.assertIsNone(entry_game(self.hub, self.user))
                self.assertFalse(user_can_run_tempvc(self.interaction(self.game)))
        self.create.assert_not_awaited()

    async def test_fixed_tft_hub_starts_a_fresh_room_on_reentry(self):
        self.hub.category_id = self.layout.hub_category_id
        self.chat.category_id = self.layout.chat_category_id
        self.guild._remove_channel(self.guild.get_channel(self.game.route_id))
        for cid in (501, 502):
            await fixtures.CentralVoiceTests.transition(self, self.game.hub_id)
            room = self.move.await_args.args[0]
            self.assertEqual(room.id, cid)
            self.assertEqual(room_game(room), self.game)
            await fixtures.CentralVoiceTests.transition(self, cid)
        self.assertEqual(self.create.await_count, 2)

    async def test_private_open_with_no_public_voice_route(self):
        self.hub.category_id = self.layout.hub_category_id
        self.chat.category_id = self.layout.chat_category_id
        self.hub.name = '♟️ TFT 開房'
        i = self.interaction(self.game)
        cards = NS(state={'settings': {'routes': {}}})
        cog = NS(bot=NS(get_cog=lambda _: cards))
        self.assertEqual(configured_game(cog, self.chat), self.game.label)
        self.assertEqual(entry_game(self.hub, self.user), self.game)
        await self.cog._create_default_room(i)
        self.assertTrue(i.response.defer.await_args.kwargs['ephemeral'])
        room = self.guild.get_channel(501)
        self.assertEqual(room.category_id, self.layout.active_category_id)
        self.assertEqual(room_game(room), self.game)
        self.assertIn(room.mention, i.edit_original_response.await_args.kwargs['content'])
        self.assertTrue(room.permissions_for(self.user).connect)
        outsider = room.permissions_for(self.guild.get_member(8))
        self.assertTrue(outsider.view_channel)
        self.assertFalse(outsider.connect)
        self.assertIsNone(voice_destination(room, {}))
        self.move.assert_not_awaited()
