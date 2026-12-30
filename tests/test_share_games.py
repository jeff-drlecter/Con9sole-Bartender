"""Offline game shortcuts with real Discord guild permissions and private navigation."""

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock, patch

import discord

import config
from cogs.community_directory import CommunityDirectory
from core.audit_monitor import ALERT_CHANNEL
from core.squad_modes import DOUBLE_UP
from features.central_layout import GAME_CHATS
from features.community_directory import Directory, DirectoryError
from features.share_games import game_actions, open_game

GID = config.GUILD_ID
SHARED = config.DAILY_CHECKIN_CHANNEL_ID
PUBLIC = config.PUBLIC_CHAT_CHANNEL_ID
CHAT = {slug: cid for cid, (_, slug, _) in GAME_CHATS.items()}
FC = CHAT['fc']


class GameShortcuts(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.access = N(viewer=Mock(return_value=True), add_share=Mock(), require_read=AsyncMock())
        self.enterContext(patch.dict(sys.modules, {'features.share_access': self.access}))
        self.enterContext(patch.object(config, 'VERIFIED_ROLE_ID', 77))
        self.enterContext(patch.object(config, 'COMMUNITY_DIRECTORY_SHARED_CHANNEL_IDS', {SHARED}))
        state = discord.Client(intents=discord.Intents.none())._connection
        self.guild = discord.Guild(state=state, data={
            'id': str(GID), 'name': 'fixture', 'owner_id': '99', 'roles': [
                {'id': str(GID), 'name': '@everyone', 'permissions': '0'},
                {'id': '77', 'name': 'Verified', 'permissions': str(discord.Permissions(
                    view_channel=True, read_message_history=True, send_messages=True).value)}]})
        for uid in (1, 2, 99):
            self.guild._add_member(discord.Member(state=state, guild=self.guild, data={
                'user': {'id': str(uid), 'username': 'member', 'discriminator': '0', 'avatar': None},
                'roles': ['77'], 'joined_at': None, 'flags': 0}))
        self.add(20, '綜合', None)
        for cid in (SHARED, PUBLIC, ALERT_CHANNEL):
            self.add(cid, '聊天', 20)
        for cid in (FC, CHAT['wwm'], CHAT['tft']):
            parent, slug, label = GAME_CHATS[cid]
            self.add(parent, label, None)
            self.add(cid, slug + '-聊天組隊💬', parent)
        self.routes = {str(GAME_CHATS[FC][0]): FC}
        self.cogs = {'SquadCards': N(state={'settings': {'routes': self.routes}}, menu_entry=AsyncMock())}
        self.fresh = AsyncMock(side_effect=self.guild.get_member)
        self.bot = N(get_cog=self.cogs.get, fetch_guild=AsyncMock(return_value=N(fetch_member=self.fresh)),
                     is_ready=lambda: True)
        self.cog = self.cogs['CommunityDirectory'] = CommunityDirectory(self.bot)
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.directory = self.cog.directory = Directory(Path(folder) / 'clubs.json', GID)

    def add(self, cid, name, parent, *, kind=None, overwrites=()):
        cls = discord.CategoryChannel if parent is None else discord.ForumChannel if kind == 15 else discord.TextChannel
        self.guild._add_channel(cls(state=self.guild._state, guild=self.guild, data={
            'id': str(cid), 'name': name, 'type': kind or (4 if parent is None else 0), 'position': 0,
            'parent_id': parent, 'permission_overwrites': list(overwrites)}))

    def click(self, uid=1, source=SHARED, *, private=False):
        response = N(is_done=Mock(return_value=False), defer=AsyncMock(), send_message=AsyncMock(),
                     send_modal=AsyncMock(), edit_message=AsyncMock())
        response.defer.side_effect = lambda **kw: setattr(response.is_done, 'return_value', True)
        return N(guild=self.guild, guild_id=GID, user=self.guild.get_member(uid), client=self.bot,
                 channel_id=source, channel=self.guild.get_channel(source), type=discord.InteractionType.component,
                 message=N(flags=N(ephemeral=private), interaction_metadata=N(user=N(id=uid))),
                 response=response, followup=N(send=AsyncMock()), edit_original_response=AsyncMock())

    def seed(self):
        for index in range(12):
            self.directory.save(f'fc-{index:02}', create=True, game='FC27' if index % 2 else 'EA SPORTS FC',
                                name=f'Club {index:02}', status='open', pic_id=2, notes='FC only')
        self.directory.save('wwm', create=True, game='Where Winds Meet', name='A', status='open',
                            pic_id=2, notes='other game')
        self.directory.save('fc-11', archived=True)

    async def directory_view(self, uid, source):
        i = self.click(uid, source)
        await open_game(i, 'fc', 'clubs')
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        i.response.edit_message.assert_not_awaited()
        i.edit_original_response.assert_not_awaited()
        reply = i.followup.send.await_args.kwargs
        self.assertTrue(reply['ephemeral'])
        self.assertEqual(reply['allowed_mentions'].to_dict(), {'parse': []})
        self.assertEqual(reply['embed'].title, '公會目錄 · EA SPORTS FC')
        return reply['view']

    async def test_two_members_open_independent_lists_and_return_to_same_filtered_page(self):
        self.seed()
        before = self.directory.path.read_bytes()
        for source in (FC, SHARED, PUBLIC):
            with self.subTest(source=source):
                first = await self.directory_view(1, source)
                other = await self.directory_view(2, source)
                self.assertIsNot(first, other)
                self.assertFalse(await first.interaction_check(self.click(2, source, private=True)))
                self.assertEqual(first.children[0].options[0].value, 'fc-00')
                self.assertEqual(len(first.children[0].options), 10)
                page = self.click(1, source, private=True)
                button = next(b for b in first.children if getattr(b, 'label', None) == '下一頁')
                await button.callback(page)
                second = page.edit_original_response.await_args.kwargs['view']
                select = second.children[0]
                self.assertEqual([o.value for o in select.options], ['fc-10'])
                self.assertEqual(other.children[0].options[0].value, 'fc-00')
                select._values = ['fc-10']
                detail = self.click(1, source, private=True)
                with patch.object(discord.Guild, 'fetch_member', return_value=self.guild.get_member(2)):
                    await select.callback(detail)
                reply = detail.edit_original_response.await_args.kwargs
                self.assertEqual(reply['embed'].title, 'Club 10')
                back = next(b for b in reply['view'].children if b.label == '返回目錄')
                click = self.click(1, source, private=True)
                await back.callback(click)
                page_two = click.edit_original_response.await_args.kwargs['view']
                self.assertEqual([o.value for o in page_two.children[0].options], ['fc-10'])
        self.assertEqual(before, self.directory.path.read_bytes())

    async def test_shared_list_denies_public_replay_wrong_source_and_role_loss(self):
        self.seed()
        view = await self.directory_view(1, PUBLIC)
        button = next(b for b in view.children if getattr(b, 'label', None) == '下一頁')
        for i in (self.click(1, PUBLIC), self.click(1, SHARED, private=True), self.click(2, PUBLIC, private=True)):
            with self.assertRaises(DirectoryError):
                await button.callback(i)
            i.edit_original_response.assert_not_awaited()
        self.routes.clear()
        revoked = self.click(1, PUBLIC, private=True)
        with self.assertRaises(DirectoryError):
            await button.callback(revoked)
        revoked.edit_original_response.assert_not_awaited()

    async def test_pic_lookup_rechecks_scope_and_rejects_reclassified_club(self):
        self.seed()
        view = await self.directory_view(1, SHARED)
        select = view.children[0]
        select._values = ['fc-00']
        self.directory.save('fc-00', game='Where Winds Meet')
        with self.assertRaises(DirectoryError):
            await select.callback(self.click(private=True))
        select._values = ['fc-01']
        i = self.click(private=True)
        self.access.viewer.side_effect = [True, False]
        with patch.object(discord.Guild, 'fetch_member', return_value=self.guild.get_member(2)):
            with self.assertRaises(DirectoryError):
                await select.callback(i)
        i.edit_original_response.assert_not_awaited()

    async def test_admin_only_maintenance_bridge_is_read_only(self):
        self.seed()
        denied = self.click(1, ALERT_CHANNEL)
        await open_game(denied, 'fc', 'clubs')
        self.assertNotIn('embed', denied.followup.send.await_args.kwargs)
        view = await self.directory_view(99, ALERT_CHANNEL)
        self.assertFalse({'建立公會卡', '已封存公會'} & {getattr(b, 'label', None) for b in view.children})

    async def test_share_only_on_active_fc_eligible_directory(self):
        for source, archived in ((CHAT['wwm'], False), (SHARED, True), (FC, False)):
            self.access.add_share.reset_mock()
            i = self.click(99, source)
            await self.cog.render_directory(i, archived=archived)
            if source == FC:
                view = i.followup.send.await_args.kwargs['view']
                self.access.add_share.assert_called_once_with(view, i, 'fc', 'clubs')
            else:
                self.access.add_share.assert_not_called()

    def test_only_supported_actions_are_exposed(self):
        self.assertEqual(game_actions('fc'), (
            ('clubs', '公會目錄'), ('find', '搵隊友'), ('voice', '開房指引'),
            ('notify', '組隊通知'), ('id', '登記 EA ID'), ('guides', '攻略情報')))
        self.assertEqual(game_actions('tft'), (
            ('find', '雙人搭檔'), ('live', '即時看板'), ('updates', '官方更新'),
            ('notify', '組隊通知'), ('id', '登記 Riot ID'), ('guides', '攻略情報')))
        self.assertEqual(game_actions('unknown'), ())
        for slug in CHAT:
            actions = game_actions(slug)
            self.assertLessEqual(len(actions), 6)
            self.assertEqual(len(dict(actions)), len(actions))
            self.assertTrue({'notify', 'find'}.issubset(dict(actions)))
        self.assertNotIn('id', dict(game_actions('hd2')))  # Only usable within an existing session.

    async def test_notification_center_is_the_existing_read_only_entry(self):
        i = self.click()
        await open_game(i, 'fc', 'notify')
        self.cogs['SquadCards'].menu_entry.assert_awaited_once_with(i)
        i.edit_original_response.assert_not_awaited()

    async def test_id_opens_only_a_blank_create_only_modal_owned_by_the_clicker(self):
        for slug in CHAT:
            if 'id' not in dict(game_actions(slug)):
                continue
            i = self.click(2)
            await open_game(i, slug, 'id')
            modal = i.response.send_modal.await_args.args[0]
            self.assertEqual(modal.manager.source.owner, 2)
            self.assertEqual(modal.manager.source.channel, SHARED)
            self.assertTrue(modal.quick)
            self.assertIsNone(modal.value.default)
            if slug in ('fc', 'tft'):
                self.assertEqual(modal.provider, {'fc': 'ea', 'tft': 'riot'}[slug])
            i.edit_original_response.assert_not_awaited()
            i.followup.send.assert_not_awaited()

    async def test_links_recheck_channel_visibility_and_never_ping(self):
        for game, key, cid, name, kind in (
            ('fc', 'guides', 1550132905802469387, 'fc27-攻略情報庫🗂️', 15),
            ('tft', 'guides', 1580883424162480278, 'tft-攻略情報庫🗂️', 15),
            ('tft', 'updates', 1580883422228774983, '官方更新-tft📢', 5),
        ):
            self.add(cid, name, 20, kind=kind)
            i = self.click()
            await open_game(i, game, key)
            reply = i.response.send_message.await_args
            self.assertIn(f'https://discord.com/channels/{GID}/{cid}', reply.args[0])
            self.assertTrue(reply.kwargs['ephemeral'])
            self.assertEqual(reply.kwargs['allowed_mentions'].to_dict(), {'parse': []})
            self.add(cid, name, 20, kind=kind, overwrites=[{
                'id': '1', 'type': 1, 'allow': '0', 'deny': str(discord.Permissions(view_channel=True).value)}])
            changed = self.click()
            await open_game(changed, game, key)
            self.assertNotIn(str(cid), changed.response.send_message.await_args.args[0])

    async def test_voice_is_private_guidance_and_bad_routes_fail_closed(self):
        for game, action in (('fc', 'voice'), ('tft', 'clubs'), ('bad', 'id'), ('fc', 'not-a-route')):
            i = self.click()
            await open_game(i, game, action)
            reply = i.response.send_message.await_args
            self.assertTrue(reply.kwargs['ephemeral'])
            self.assertEqual(str(FC) in reply.args[0], action == 'voice')
            i.response.send_modal.assert_not_awaited()
            i.edit_original_response.assert_not_awaited()

    async def test_game_board_is_personal_and_uses_checked_sources(self):
        cid = CHAT['tft']
        book = N(clock=lambda: 1, all=lambda: [], interests=lambda: [])
        self.cogs['SquadPlans'] = N(book=book, bot=self.bot)
        for slug, action in [('tft', 'live'), ('tft', 'find'), ('fc', 'find')]:
            i = self.click(2, PUBLIC)
            target = CHAT[slug]
            with patch('features.plan_services.fresh_source', return_value=(i.user, self.guild.get_channel(target))) as fresh:
                await open_game(i, slug, action)
            fresh.assert_awaited_once_with(self.guild, 2, target)
            i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            i.edit_original_response.assert_not_awaited()
            self.access.viewer.assert_called_with(i, slug)
            reply = i.followup.send.await_args
            self.assertTrue(reply.kwargs['ephemeral'])
            self.assertIn(str(target), reply.args[0])
            embed = reply.kwargs['embed']
            self.assertEqual('即時看板' in embed.title, action == 'live')
            self.assertEqual(DOUBLE_UP in embed.description, slug == 'tft' and action == 'find')
        i = self.click()
        self.access.viewer.return_value = False
        with patch('features.plan_services.fresh_source', return_value=(i.user, self.guild.get_channel(cid))):
            await open_game(i, 'tft', 'live')
        self.assertNotIn('embed', i.followup.send.await_args.kwargs)
        self.assertNotIn(str(cid), i.followup.send.await_args.args[0])
