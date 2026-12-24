"""Offline guild directory scopes with real Discord role and channel overwrites."""
import unittest
from types import SimpleNamespace as N
from unittest.mock import patch

import discord

import config
from features.community_scope import directory_games
from features.squad_chat_prompt import GAME_CHATS

FC = config.FC_WELCOME_PILOT_CHANNEL_ID
WWM = 1564316427341664306
SHARED = config.DAILY_CHECKIN_CHANNEL_ID
GID = config.GUILD_ID
VIEW = discord.Permissions(view_channel=True).value


class DirectoryScopeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(config, 'COMMUNITY_DIRECTORY_SHARED_CHANNEL_IDS',
                                       frozenset({SHARED}), create=True))
        self.state = discord.Client(intents=discord.Intents.none())._connection
        self.guild = self.make_guild()
        self.viewer = self.member()
        self.guild._add_member(self.viewer)
        self.fresh = self.member(guild=self.make_guild())
        self.routes = {str(GAME_CHATS[FC][0]): FC}
        self.cards = N(state={'settings': {'routes': self.routes}})
        self.cog = N(bot=N(get_cog=lambda name: self.cards if name == 'SquadCards' else None))
        for cid in (FC, WWM):
            parent, slug, game = GAME_CHATS[cid]
            self.add(parent, '🎮｜' + game)
            self.add(cid, slug + '-吹水組隊💬', parent)
        self.add(20, '俱樂部服務')
        self.add(SHARED, '每日簽到', 20)

    def make_guild(self, gid=GID, permissions=VIEW):
        return discord.Guild(state=self.state, data={
            'id': str(gid), 'name': 'fixture', 'owner_id': '999',
            'roles': [{'id': str(gid), 'name': '@everyone', 'permissions': str(permissions)},
                      {'id': '77', 'name': 'game', 'permissions': '0'}],
        })

    def member(self, roles=(), *, guild=None, uid=10):
        return discord.Member(state=self.state, guild=guild or self.guild, data={
            'user': {'id': str(uid), 'username': 'player', 'discriminator': '0', 'avatar': None},
            'roles': list(roles), 'joined_at': None, 'flags': 0,
        })

    def add(self, cid, name, parent=None, overwrites=()):
        cls = discord.CategoryChannel if parent is None else discord.TextChannel
        channel = cls(state=self.state, guild=self.guild, data={
            'id': str(cid), 'name': name, 'type': 4 if parent is None else 0, 'position': 0,
            'parent_id': parent, 'permission_overwrites': list(overwrites),
        })
        self.guild._add_channel(channel)
        return channel

    def games(self, cid, **overrides):
        interaction = N(guild=self.guild, guild_id=GID, user=self.viewer,
                        channel=self.guild.get_channel(cid), channel_id=cid)
        vars(interaction).update(overrides)
        return directory_games(self.cog, interaction, self.fresh)

    def test_sections_shared_and_legacy_settings(self):
        self.assertEqual(self.games(FC), ('EA SPORTS FC',))
        self.assertEqual(self.games(WWM), ('Where Winds Meet',))
        self.add(55, '同區討論', GAME_CHATS[WWM][0])
        self.assertEqual(self.games(55), ('Where Winds Meet',))
        self.assertEqual(self.games(SHARED), ('EA SPORTS FC', 'Where Winds Meet'))
        self.routes.clear()
        self.assertEqual(self.games(FC), ())
        self.assertEqual(self.games(SHARED), ('Where Winds Meet',))
        self.cards.state['settings'].update(category=GAME_CHATS[FC][0], destination=FC)
        self.assertEqual(self.games(FC), ('EA SPORTS FC',))

    def test_visibility_rechecked_for_submit_fetched_and_cached_member(self):
        fc = self.guild.get_channel(FC)
        self.add(FC, fc.name, fc.category_id, [
            {'id': str(GID), 'type': 0, 'deny': str(VIEW), 'allow': '0'},
            {'id': '77', 'type': 0, 'deny': '0', 'allow': str(VIEW)},
        ])
        self.assertEqual(self.games(SHARED), ('Where Winds Meet',))
        self.viewer = self.member(['77'])
        self.guild._add_member(self.viewer)
        self.assertEqual(self.games(FC), ())
        self.fresh = self.member(['77'], guild=self.make_guild())
        self.assertEqual(self.games(FC), ('EA SPORTS FC',))
        self.assertEqual(self.games(FC, user=self.member()), ())
        self.guild._add_member(self.member())
        self.assertEqual(self.games(FC), ())
        self.assertEqual(self.games(SHARED), ('Where Winds Meet',))
        self.add(SHARED, '每日簽到', 20, [
            {'id': '10', 'type': 1, 'deny': str(VIEW), 'allow': '0'}])
        self.assertEqual(self.games(SHARED), ())

    def test_unknown_test_template_or_ambiguous_shared_section(self):
        for parent, name in ((30, 'EA SPORTS FC'), (31, '功能測試區'),
                             (config.TEMPLATE_CATEGORY_ID, '樣板')):
            self.add(parent, name)
            self.add(40, 'fc-吹水組隊💬', parent)
            self.routes[str(parent)] = 40
            self.assertEqual(self.games(40), ())
            self.add(SHARED, '每日簽到', parent)
            self.assertEqual(self.games(SHARED), ())
        self.add(config.SQUAD_TEST_CHANNEL_ID, '體驗交流', GAME_CHATS[FC][0])
        self.assertEqual(self.games(config.SQUAD_TEST_CHANNEL_ID), ())
        self.add(SHARED, '每日簽到', GAME_CHATS[FC][0])
        self.assertEqual(self.games(SHARED), ())

    def test_deleted_renamed_reparented_or_orphan_destination(self):
        channel = self.guild.get_channel(WWM)
        self.guild._remove_channel(channel)
        self.add(41, channel.name, channel.category_id)
        self.assertEqual(self.games(41), ())
        self.add(WWM, '搵人開黑🎮', channel.category_id)
        self.assertEqual(self.games(SHARED), ('EA SPORTS FC', 'Where Winds Meet'))
        self.add(WWM, channel.name, GAME_CHATS[FC][0])
        self.assertEqual(self.games(WWM), ())
        self.add(WWM, channel.name, 20)
        self.assertEqual(self.games(WWM, channel=channel), ())
        self.assertEqual(self.games(SHARED), ('EA SPORTS FC',))
        self.guild._add_channel(channel)
        self.guild._remove_channel(channel.category)
        self.assertEqual(self.games(WWM), ())
        self.assertEqual(self.games(SHARED), ('EA SPORTS FC',))

    def test_conflicting_routes_and_unavailable_settings(self):
        with patch.dict(self.routes, {'99': FC}):
            self.assertEqual(self.games(FC), ())
        with patch.dict(self.routes, {str(GAME_CHATS[WWM][0]): 555}):
            self.assertEqual(self.games(WWM), ())
        for settings in (None, {'routes': []}, {'routes': {'junk': FC}},
                         {'routes': self.routes, 'category': GAME_CHATS[FC][0], 'destination': 555}):
            self.cards.state['settings'] = settings
            self.assertEqual(self.games(SHARED), ())
        self.cards = None
        self.assertEqual(self.games(SHARED), ())

    def test_ambiguous_game_parent_or_conflicting_edition(self):
        with patch.dict(GAME_CHATS, {999: (GAME_CHATS[FC][0], 'copy', 'Where Winds Meet')}):
            self.assertEqual(self.games(FC), ())
            self.assertEqual(self.games(SHARED), ('Where Winds Meet',))
        cid, (parent, _, _) = next((cid, route) for cid, route in GAME_CHATS.items() if route[1] == 'gta')
        self.add(parent, '🎮｜GTA VI')
        self.add(cid, 'gta-吹水組隊', parent)
        self.assertEqual(self.games(cid), ())

        self.add(parent, '🎮｜GTA VI 專區')
        self.assertEqual(self.games(cid), ())
        self.add(GAME_CHATS[FC][0], '🎮｜EA SPORTS FC / Monster Hunter')
        self.assertEqual(self.games(FC), ())
        self.assertEqual(self.games(SHARED), ('Where Winds Meet',))

    def test_live_category_titles_are_exact_and_directory_only(self):
        for slug, title in [('apex', '🔫｜EA Apex Legends'),
                            ('tfd', '🐰｜The First Descendant 第一繼承者')]:
            cid, (parent, _, game) = next((cid, row) for cid, row in GAME_CHATS.items() if row[1] == slug)
            self.add(parent, title)
            self.add(cid, slug + '-吹水組隊💬', parent)
            self.assertEqual(self.games(cid), (game,))
            self.assertIn(game, self.games(SHARED))
            self.add(parent, title + ' / Monster Hunter')
            self.assertEqual(self.games(cid), ())
            self.assertNotIn(game, self.games(SHARED))

    def test_wrong_guild_unknown_role_or_indeterminate_view(self):
        self.assertEqual(self.games(SHARED, guild_id=888), ())
        self.assertEqual(self.games(SHARED, user=self.member(guild=self.make_guild(888))), ())
        self.assertEqual(self.games(SHARED, user=self.member(uid=44)), ())
        self.assertEqual(self.games(SHARED, user=self.member(['404'])), ())
        with patch.object(discord.TextChannel, 'permissions_for', side_effect=RuntimeError):
            self.assertEqual(self.games(SHARED), ())
        with patch.object(self.guild, 'unavailable', True):
            self.assertEqual(self.games(SHARED), ())
        self.fresh = self.member(guild=self.make_guild(permissions=0))
        self.assertEqual(self.games(SHARED), ())
        self.fresh = self.member()
        self.guild._remove_member(self.viewer)
        self.assertEqual(self.games(SHARED), ())

    async def test_real_menu_and_slash_route_to_the_same_game_bound_form(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import AsyncMock, Mock
        from cogs.community_directory import CommunityDirectory
        from features.community_directory import Directory

        cog = CommunityDirectory(self.cog.bot)
        folder = self.enterContext(tempfile.TemporaryDirectory())
        cog.directory = Directory(Path(folder) / 'directory.json', GID)
        self.viewer = self.member(['77'])
        self.guild._add_member(self.viewer)
        self.fresh = self.member(['77'], guild=self.make_guild())
        cog.bot.fetch_guild = AsyncMock(return_value=N(fetch_member=AsyncMock(return_value=self.fresh)))
        self.enterContext(patch('core.permissions.HELPER_ROLE_IDS', {77}))

        def interaction(cid):
            response = N(is_done=Mock(return_value=False), send_modal=AsyncMock(), defer=AsyncMock(),
                         send_message=AsyncMock())
            response.defer.side_effect = lambda **kw: setattr(response.is_done, 'return_value', True)
            return N(guild=self.guild, guild_id=GID, user=self.viewer, channel_id=cid,
                     channel=self.guild.get_channel(cid), response=response, followup=N(send=AsyncMock()))

        for cid, game in ((FC, 'EA SPORTS FC'), (WWM, 'Where Winds Meet')):
            menu = interaction(cid)
            await cog.menu_entry(menu)
            result = menu.followup.send.call_args.kwargs
            self.assertTrue(result['ephemeral'])
            self.assertEqual(result['allowed_mentions'].to_dict(), {'parse': []})
            self.assertIn(game, result['embed'].title)
            button = next(it for it in result['view'].children if it.label == '建立公會卡')
            first, second = interaction(cid), interaction(cid)
            await button.callback(first)
            await CommunityDirectory.create.callback(cog, second)
            for launch in (first, second):
                form = launch.response.send_modal.call_args.args[0]
                self.assertIn(game, form.title)
                self.assertFalse(hasattr(form, 'game') or hasattr(form, 'key'))
        self.assertFalse(cog.directory.path.exists())

    def test_staff_display_checks_actual_member_game_overwrites_and_eligibility(self):
        from features.community_management import assignments
        info = {'jobs': {'deputy': {'uid': 10, 'accepted': True}}}

        def displayed():
            return '<@10>' in ''.join(assignments(self.cog, self.guild, info, 'EA SPORTS FC'))

        with patch.object(config, 'VERIFIED_ROLE_ID', 77):
            self.assertFalse(displayed())
            self.guild._add_member(self.member(['77']))
            self.assertTrue(displayed())
            self.add(FC, 'fc-吹水組隊💬', GAME_CHATS[FC][0], [
                {'id': '10', 'type': 1, 'deny': str(VIEW), 'allow': '0'}])
            self.assertFalse(displayed())
            self.add(FC, 'fc-吹水組隊💬', GAME_CHATS[FC][0])
            self.assertTrue(displayed())
            self.guild._add_member(self.member())
            self.assertFalse(displayed())
