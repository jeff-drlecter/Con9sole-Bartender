"""Real endpoint IDs with synthetic SDK members. Never contact Discord."""
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

import discord

from cogs.tempvc import user_can_run_tempvc
from features.central_layout import production_layout, SPORTS
from features.central_voice import entry_game, hub_game, room_game, maintenance_pairs
from features.game_routing import voice_destination
from features.hub_profiles import PROFILES
import test_central_voice as sdk

BOT_ROLE = 1417493340819292360
ROUTES = {str(route): chat for chat, (route, _, _) in SPORTS.items()}


class Games(unittest.IsolatedAsyncioTestCase):
    create_payload = sdk.CentralVoiceTests.create_payload
    interaction = sdk.CentralVoiceTests.interaction

    def setUp(self):
        sdk.CentralVoiceTests.setUp(self)
        data = tomllib.loads((Path(__file__).resolve().parents[1] / 'fly.toml').read_text())
        layout = self.layout = production_layout(data['env']['CENTRAL_GAME_LAYOUT'])
        self.assertEqual(len(layout.games), 11)
        self.assertEqual(sum(len(p[2]) for p in PROFILES.values()), 121)
        self.enterContext(patch('features.central_layout.PRODUCTION', layout))
        guild = self.guild
        for cid in (layout.hub_category_id, layout.chat_category_id, layout.active_category_id):
            guild._add_channel(discord.CategoryChannel(guild=guild, state=self.state, data=sdk.channel(cid, 4)))
        self.games = [g for g in layout.games if g.hub_id in PROFILES]
        self.assertEqual(len(self.games), 10)
        for game in self.games:
            chat, role, grants = PROFILES[game.hub_id]
            self.assertEqual((chat, role), (game.chat_id, game.role_id))
            for rid in grants:
                if not guild.get_role(rid):
                    row = dict(id=rid, name='role')
                    if rid == BOT_ROLE:
                        row.update(managed=True, tags={'bot_id': str(guild.me.id)})
                    guild._roles[rid] = discord.Role(guild=guild, state=self.state, data=row)
            acl = [dict(id=k, type=0, allow=a, deny=d) for k, (a, d) in grants.items()]
            hub = discord.VoiceChannel(guild=guild, state=self.state,
                data=sdk.channel(game.hub_id, 2, layout.hub_category_id, acl))
            hub.name = 'renamed'
            guild._add_channel(hub)
            guild._add_channel(discord.TextChannel(guild=guild, state=self.state, data=sdk.channel(
                chat, 0, layout.chat_category_id, [sdk.grant(guild.id, view_channel=False),
                                                  sdk.grant(role, view_channel=True)])))
        guild.me._roles.append(BOT_ROLE)

    def test_independent_hubs_require_exact_thread_grants(self):
        # Raw Discord overwrites include flags hidden by the voice editor.
        for hid, private in ((1401291349382398072, False), (1464936613309186255, True)):
            with self.subTest(hub=hid):
                game = next(g for g in self.games if g.hub_id == hid)
                hub = self.guild.get_channel(hid)
                self.assertEqual(hub_game(hub), game)
                for ow in hub._overwrites:
                    if ow.id not in (game.role_id, BOT_ROLE):
                        continue
                    for flag, expected in (
                        ("send_messages_in_threads", True),
                        ("create_public_threads", ow.id == game.role_id),
                        ("create_private_threads", ow.id == game.role_id and private),
                        ("manage_threads", False),
                    ):
                        bit = discord.Permissions.VALID_FLAGS[flag]
                        self.assertEqual(bool(ow.allow & bit), expected)
                        ow.allow ^= bit
                        self.assertIsNone(hub_game(hub))
                        ow.allow ^= bit
                self.assertEqual(hub_game(hub), game)

    async def test_each_hub_membership_partial_move_and_acl_drift(self):
        for game in self.games:
            with self.subTest(game=game.label):
                self.user._roles.append(game.role_id)
                hub = self.guild.get_channel(game.hub_id)
                chat = self.guild.get_channel(game.chat_id)
                self.assertEqual(entry_game(hub, self.user), game)
                self.assertTrue(user_can_run_tempvc(self.interaction(game)))
                self.assertFalse(user_can_run_tempvc(self.interaction(game, uid=8)))
                self.assertFalse(hub.permissions_for(self.guild.get_member(8)).view_channel)
                chat.category_id = game.route_id
                self.assertIsNone(entry_game(hub, self.user))
                chat.category_id = self.layout.chat_category_id
                hub.category_id = game.route_id
                self.assertIsNone(entry_game(chat, self.user))
                hub.category_id = self.layout.hub_category_id
                for ow in hub._overwrites:
                    for field in ('allow', 'deny'):
                        initial = getattr(ow, field)
                        setattr(ow, field, initial ^ discord.Permissions.connect.flag)
                        self.assertIsNone(hub_game(hub))
                        setattr(ow, field, initial)
                self.assertEqual(hub_game(hub), game)
                self.user._roles.remove(game.role_id)
                self.assertIsNone(entry_game(hub, self.user))
        self.create.assert_not_awaited()

    async def test_switch_from_fc_through_all_hubs_without_waiting_for_deletion(self):
        fc = next(g for g in self.games if g.label == "EA SPORTS FC")
        gta = next(g for g in self.games if g.label == "GTA")
        visits = [fc, gta, fc, *(g for g in self.games if g not in (fc, gta))]
        for game in self.games:
            self.user._roles.add(game.role_id)
        for index, game in enumerate(visits, 1):
            with self.subTest(game=game.label, visit=index):
                await sdk.CentralVoiceTests.transition(self, game.hub_id)
                self.assertEqual(self.move.await_count, index)
                room = self.move.await_args.args[0]
                self.assertEqual(room_game(room), game)
                self.assertEqual(room.category_id, self.layout.active_category_id)
                self.assertEqual(room.id, 500 + index)
                await sdk.CentralVoiceTests.transition(self, room.id)
        self.assertEqual(self.create.await_count, len(visits))

    async def test_private_creation_and_explicit_routes(self):
        for game in self.games:
            with self.subTest(game=game.label):
                self.user._roles.append(game.role_id)
                i = self.interaction(game)
                await self.cog._create_default_room(i)
                self.assertTrue(i.response.defer.await_args.kwargs['ephemeral'])
                room = self.guild.get_channel(501)
                self.assertEqual(room_game(room), game)
                self.assertEqual(room.category_id, self.layout.active_category_id)
                self.assertEqual(set(r.id for r in room.overwrites), {self.guild.id, self.guild.me.id, game.role_id})
                self.assertTrue(room.permissions_for(self.user).connect)
                outsider = room.permissions_for(self.guild.get_member(8))
                self.assertTrue(outsider.view_channel)
                self.assertFalse(outsider.connect)
                self.assertEqual(voice_destination(room, ROUTES), ROUTES.get(str(game.route_id)))
                self.assertIsNone(voice_destination(room, {}))
                self.assertIsNone(voice_destination(room, dict(zip(ROUTES, reversed(list(ROUTES.values()))))))
                self.assertIn(room.mention, i.edit_original_response.await_args.kwargs['content'])
                self.guild._remove_channel(room)
                self.user._roles.remove(game.role_id)
                sdk.tempvc_storage.forget(501)
        self.assertEqual(self.create.await_count, len(self.games))
        self.move.assert_not_awaited()

    async def test_private_admin_inspection_is_read_only(self):
        game = self.games[0]
        i = self.interaction(game, uid=9)
        i.type = discord.InteractionType.application_command
        self.assertFalse(maintenance_pairs(i))
        i.channel_id = 1569717305489752216
        self.assertIn('集中 10 · 原區 0 · 待核 1', maintenance_pairs(i))  # TFT omitted here
        chat, hub = self.guild.get_channel(game.chat_id), self.guild.get_channel(game.hub_id)
        self.guild._add_channel(discord.CategoryChannel(guild=self.guild, state=self.state,
            data={**sdk.channel(game.route_id, 4), 'name': game.legacy_title}))
        chat.category_id = game.route_id
        self.assertIn('集中 9 · 原區 0 · 待核 2', maintenance_pairs(i))
        hub.category_id = game.route_id
        self.assertIn('集中 9 · 原區 1 · 待核 1', maintenance_pairs(i))
        hub._overwrites[0].allow ^= discord.Permissions.connect.flag
        self.assertIn('集中 9 · 原區 0 · 待核 2', maintenance_pairs(i))
        i.type = discord.InteractionType.component
        self.assertFalse(maintenance_pairs(i))
        i.type = discord.InteractionType.application_command
        i.user = self.user
        self.assertFalse(maintenance_pairs(i))
        self.create.assert_not_awaited()

    async def test_owner_extra_role_cannot_enable_voice_without_series_policy(self):
        for game in self.games:
            hub = self.guild.get_channel(game.hub_id)
            role = self.guild.get_role(game.role_id)
            if game.label == "GTA":
                continue
            default = self.guild.default_role
            extra = self.guild.get_role(301)
            self.user._roles.append(game.role_id)
            for permission in ('connect', 'speak'):
                if getattr(hub.overwrites_for(role), permission) is not None:
                    continue
                with self.subTest(game=game.label, flag=permission):
                    mask = getattr(discord.Permissions, permission).flag
                    default._permissions &= ~mask
                    extra._permissions |= mask
                    self.assertTrue(getattr(hub.permissions_for(self.user), permission))
                    self.assertFalse(getattr(hub.permissions_for(role), permission))
                    self.assertIsNone(hub_game(hub))
                    self.assertIsNone(entry_game(hub, self.user))
                    role._permissions |= mask
                    self.assertEqual(hub_game(hub), game)
                    role._permissions &= ~mask
                    extra._permissions &= ~mask
                    default._permissions |= mask
            self.user._roles.remove(game.role_id)
        self.create.assert_not_awaited()

    async def test_gta_series_like_fc_only_for_new_rooms(self):
        game = next(g for g in self.games if g.label == 'GTA')
        hub = self.guild.get_channel(game.hub_id)
        self.guild.default_role._permissions = discord.Permissions(view_channel=True).value
        self.guild.get_role(301)._permissions = discord.Permissions(connect=True, speak=True).value
        self.user._roles.append(game.role_id)
        peer = self.guild.get_member(8)
        peer._roles.append(game.role_id)
        self.assertIsNone(entry_game(hub, peer))
        self.assertFalse(hub.permissions_for(peer).connect)
        self.assertTrue(user_can_run_tempvc(self.interaction(game)))
        await self.cog._create_default_room(self.interaction(game))
        room = self.guild.get_channel(501)
        self.assertEqual(room_game(room), game)
        self.assertTrue(room.permissions_for(peer).connect)
        self.assertTrue(room.permissions_for(peer).speak)
        self.assertFalse(hub.permissions_for(peer).connect)
        peer._roles.remove(game.role_id)
        peer._roles.append(301)
        self.assertTrue(room.permissions_for(peer).view_channel)
        self.assertFalse(room.permissions_for(peer).connect)
        self.assertIsNone(entry_game(hub, peer))
