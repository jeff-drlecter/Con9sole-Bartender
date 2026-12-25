"""Synthetic Discord channels with two games sharing a physical category."""
import unittest
from unittest.mock import patch

import discord

from cogs.member_entry import game_entry_moves
from features.central_layout import Game, Layout
from features.club_live_preferences import GAME_ACCESS, priorities
from features.community_scope import member_game_visible, member_pair_visible
from features.squad_game_chat import GAME_CHATS
import test_community_scope as scope


FC, WWM = scope.FC, scope.WWM
CHAT = 811
LAYOUT = Layout(CHAT, 812, 813, tuple(
    Game(cid, hub, GAME_ACCESS[cid], GAME_CHATS[cid][2], GAME_CHATS[cid][0])
    for cid, hub in ((FC, 814), (WWM, 815))
))


class CentralMemberTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch('features.central_layout.PRODUCTION', LAYOUT))
        f = self.f = scope.DirectoryScopeTests()
        # Run fixture cleanup on this test's active IsolatedAsyncio runner.
        f.enterContext = self.enterContext
        f.setUp()
        f.add(CHAT, '共用聊天')
        self.old = f.guild.get_channel(FC)
        f.add(FC, '隨意改名', CHAT)
        f.add(WWM, '完全一樣也可以', CHAT)

    async def test_private_menu_and_slash_create_only_the_source_game(self):
        await self.f.test_real_menu_and_slash_route_to_the_same_game_bound_form()

    def test_only_registered_chat_sources_and_separate_shared_entry(self):
        f = self.f
        self.assertEqual(f.games(FC), ('EA SPORTS FC',))
        self.assertEqual(f.games(WWM), ('Where Winds Meet',))
        self.assertEqual(f.games(scope.SHARED), ('EA SPORTS FC', 'Where Winds Meet'))
        self.assertEqual(f.games(FC, channel=self.old), ())
        for parent in (CHAT, 812, 813):
            if parent != CHAT:
                f.add(parent, 'EA SPORTS FC')
            f.add(888, 'fc-吹水組隊💬', parent)
            f.add(scope.SHARED, '每日簽到', parent)
            self.assertEqual(f.games(888), ())
            self.assertEqual(f.games(scope.SHARED), ())
        with patch('features.central_layout.PRODUCTION', None):
            self.assertEqual(f.games(FC), ())
            self.assertEqual(f.games(WWM), ())

    def test_old_section_retains_exact_title_check_during_transition(self):
        f = self.f
        f.add(42, '原區討論', self.old.category_id)
        self.assertEqual(f.games(42), ('EA SPORTS FC',))
        f.add(self.old.category_id, 'EA SPORTS FC / Monster Hunter')
        self.assertEqual(f.games(42), ())
        self.assertEqual(f.games(FC), ('EA SPORTS FC',))

    def test_recheck_explicit_routes_and_member_visibility(self):
        f = self.f
        with patch.dict(f.routes, clear=True):
            self.assertEqual(f.games(FC), ())
            self.assertEqual(f.games(scope.SHARED), ('Where Winds Meet',))
        with patch.dict(f.routes, {str(CHAT): FC}):
            self.assertEqual(f.games(FC), ())
            self.assertEqual(f.games(WWM), ())
        self.assertTrue(member_pair_visible(f.cog, f.guild, f.fresh, 'EA SPORTS FC'))
        f.add(FC, 'FC', CHAT, [
            dict(id=str(f.viewer.id), type=1, allow='0', deny=str(scope.VIEW))])
        self.assertEqual(f.games(FC), ())
        self.assertEqual(f.games(scope.SHARED), ('Where Winds Meet',))
        self.assertFalse(member_game_visible(f.cog, f.guild, f.viewer, 'EA SPORTS FC'))
        self.assertFalse(member_pair_visible(f.cog, f.guild, f.fresh, 'EA SPORTS FC'))

    def test_ranking_uses_logical_section_and_per_channel_game_overwrite(self):
        f = self.f
        rid = GAME_ACCESS[WWM]
        f.guild._add_role(discord.Role(guild=f.guild, state=f.state, data={
            'id': str(rid), 'name': 'WWM', 'permissions': '0'}))
        viewer = f.member([str(rid)])
        acl = [dict(id=str(scope.GID), type=0, deny=str(scope.VIEW), allow='0'),
               dict(id=str(rid), type=0, deny='0', allow=str(scope.VIEW))]
        f.add(42, '原區討論', self.old.category_id)
        f.add(43, '一般聊天', CHAT)
        f.add(WWM, 'WWM', CHAT, acl)
        ranks = priorities(f.cog, viewer, f.guild.get_channel(FC))
        self.assertEqual(ranks.section, {FC, 42})
        self.assertEqual(ranks.selected, {WWM})
        self.assertEqual([ranks.rank(cid) for cid in (FC, 42, WWM, 43)], [0, 1, 2, 3])
        self.assertFalse(priorities(f.cog, viewer, f.guild.get_channel(43)).section)
        f.add(WWM, 'WWM', CHAT, acl + [
            dict(id=str(viewer.id), type=1, allow='0', deny=str(scope.VIEW))])
        self.assertFalse(priorities(f.cog, viewer, f.guild.get_channel(FC)).selected)
        f.add(CHAT, 'WWM', overwrites=acl)
        f.add(WWM, 'WWM', CHAT)
        self.assertFalse(priorities(f.cog, viewer, f.guild.get_channel(FC)).selected)

    def test_admin_sort_skips_single_pilot_without_disabling_old_sections(self):
        f = self.f
        parent = GAME_CHATS[WWM][0]
        original = f.add(WWM, 'WWM', parent)
        f.add(42, '一般', CHAT)
        f.add(43, '一般', parent)
        self.assertEqual(game_entry_moves(f.guild), [original])
