"""Offline Discord component replays for the public guide and private introduction."""
import unittest
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import config
from cogs.member_entry import BARTENDER_GUIDE_CHANNEL_ID, BARTENDER_GUIDE_MESSAGE_ID, MemberEntryView
from cogs.menu import Menu
from cogs.squad_plans import SquadPlans
from features.assistant_intro import GuideActions, GuideIntro, guide_payload, open_intro
from features.menu_search import find_paths
from features.menu_views import QuickBarView
from quick_bar_fakes import interaction


def click(*, private=False, verified=True):
    i = interaction()
    i.guild_id = i.guild.id = config.GUILD_ID
    i.user.pending = False
    i.user.roles = [N(id=config.VERIFIED_ROLE_ID, managed=True)] if verified else []
    i.type = discord.InteractionType.component
    i.message.flags = discord.MessageFlags(ephemeral=private)
    i.app_permissions = discord.Permissions(attach_files=True, embed_links=True)
    return i


def button(view, key):
    return next(item for item in view.children if item.custom_id == key)


def guide_click(**kwargs):
    i = click(**kwargs)
    i.channel_id = i.channel.id = BARTENDER_GUIDE_CHANNEL_ID
    i.message.id = BARTENDER_GUIDE_MESSAGE_ID
    i.message.webhook_id = None
    i.message.author.id = i.client.user.id = 123
    return i


class ServiceGuideTests(unittest.IsolatedAsyncioTestCase):
    async def open(self, i):
        # Use the same persistent ID registered on restart, without editing the public card.
        await button(MemberEntryView(welcome=True), 'entry:intro:v2').callback(i)
        reply = i.response.send_message.await_args.kwargs
        self.assertTrue(reply['ephemeral'])
        i.message.edit.assert_not_awaited()
        i.channel.send.assert_not_called()
        return reply['view']

    async def test_consolidated_shortcuts_match_persistent_handlers(self):
        public = guide_payload(guide_click())['view']
        self.assertEqual([len(row['components']) for row in public.to_components()], [2, 2, 2])
        self.assertEqual({x.label for x in public.children}, {
            '認識助手', '開啟功能', '找隊友／約一局', '我的會員卡', '選擇遊戲', '語言設定'})
        for key, restored in [('entry:language:v1', MemberEntryView(legacy=True)),
                              ('entry:games:v2', MemberEntryView(previous=True)),
                              ('entry:menu:v2', MemberEntryView(welcome=True))]:
            for version in (public, restored):
                i = guide_click(verified=False)
                handler = AsyncMock()
                i.client.get_cog.return_value = N(menu_entry=handler, open_main_menu=handler)
                with patch('core.newcomer_routes.Source.resolve', return_value=(i.user, i.channel, None)):
                    await button(version, key).callback(i)
                if key == 'entry:games:v2':
                    self.assertTrue(i.response.defer.await_args.kwargs['ephemeral'])
                    self.assertTrue(i.followup.send.await_args.kwargs['ephemeral'])
                    self.assertIn('<id:customize>', i.followup.send.await_args.kwargs['content'])
                    i.user.add_roles.assert_not_called()
                else:
                    i.client.get_cog.assert_called_once_with(
                        'Menu' if key == 'entry:menu:v2' else 'LanguagePreferences')
                    handler.assert_awaited_once_with(i)
                i.channel.send.assert_not_called()
                j = guide_click()
                j.channel.permissions_for.return_value.view_channel = False
                await button(version, key).callback(j)
                self.assertTrue(j.response.send_message.await_args.kwargs['ephemeral'])
                j.client.get_cog.assert_not_called()
                j.channel.send.assert_not_called()

    async def test_public_plan_stays_guarded_before_and_after_restart(self):
        for view in (guide_payload(guide_click())['view'], GuideActions()):
            for verified, pending in ((False, False), (True, True)):
                i = guide_click(verified=verified)
                i.user.pending = pending
                await button(view, 'assistant:team:v1').callback(i)
                i.client.get_cog.assert_not_called()
                self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])
                self.assertIn('我是人類', i.response.send_message.await_args.args[0])
                i.channel.send.assert_not_called()

    async def test_guide_only_with_or_without_game_or_embed_access(self):
        for verified in (True, False):
            i = guide_click(verified=verified)
            i.app_permissions.embed_links = verified
            view = await self.open(i)
            self.assertIsInstance(view, GuideIntro)
            self.assertEqual({c.label for c in view.children}, {
                '找隊友', '認識新朋友', '設定遊戲 ID', '俱樂部娛樂', '全部功能', '選擇遊戲',
                '我的會員卡', '語音教學', '邀請朋友', '通知設定', '語言設定', '聯絡 Helper'})
            self.assertEqual([len(row['components']) for row in view.to_components()], [3, 3, 3, 2, 1])
            if not verified:
                self.assertIn('我是人類', i.response.send_message.await_args.kwargs['content'])
                j = guide_click(private=True, verified=False)
                await view.team.callback(j)
                j.client.get_cog.assert_not_called()
                self.assertTrue(j.response.send_message.await_args.kwargs['ephemeral'])
        for fault in ('channel', 'message', 'webhook', 'author', 'private'):
            i = guide_click(private=fault == 'private')
            if fault == 'channel':
                i.channel_id = config.WELCOME_CHANNEL_ID
            if fault == 'message':
                i.message.id += 1
            if fault == 'webhook':
                i.message.webhook_id = 11
            if fault == 'author':
                i.message.author.id += 1
            if fault == 'private':
                await open_intro(i)
                view = i.response.edit_message.await_args.kwargs['view']
            else:
                view = await self.open(i)
            self.assertNotIsInstance(view, GuideIntro)

    async def test_private_owner_and_instructions_do_not_invite_or_change_settings(self):
        view = await self.open(guide_click())
        for name, expected in [('invite', '社群資訊'), ('voice', '120 秒'), ('notifications', '我的組隊通知')]:
            i = guide_click(private=True)
            self.assertTrue(await view.interaction_check(i))
            await getattr(view, name).callback(i)
            self.assertIn(expected, i.response.send_message.await_args.args[0])
            self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])
            i.client.get_cog.assert_not_called()
            i.channel.create_invite.assert_not_called()
            i.channel.send.assert_not_called()
        for fault in ('lost', 'other', 'channel', 'public'):
            i = guide_click(private=fault != 'public')
            if fault == 'lost':
                i.permissions.view_channel = False
            if fault == 'other':
                i.user.id += 1
            if fault == 'channel':
                i.channel_id += 1
            self.assertFalse(await view.interaction_check(i))
            self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])

    async def test_access_routes_use_existing_destinations_and_deny_lost_access(self):
        view = await self.open(guide_click())
        for verified, target in [(True, config.SUPPORT_CHANNEL_ID), (False, config.WELCOME_CHANNEL_ID)]:
            for action in ('help', 'choose'):
                for allowed in (True, False):
                    i = guide_click(private=True, verified=verified)
                    dest = MagicMock(spec=discord.TextChannel)
                    dest.id, dest.guild, dest.nsfw, dest.mention = target, i.guild, False, f'<#{target}>'
                    dest.permissions_for.return_value = discord.Permissions.all()
                    dest.permissions_for.return_value.send_messages = allowed
                    with patch('core.newcomer_routes.fresh_access', AsyncMock(return_value=(i.user, dest))) as lookup, \
                            patch('core.private_source.fresh_access', AsyncMock(return_value=(i.user, i.channel))):
                        await getattr(view, action).callback(i)
                    reply = i.followup.send.await_args.kwargs
                    self.assertTrue(reply['ephemeral'])
                    if action == 'help':
                        lookup.assert_awaited_once_with(i.guild, i.user.id, target)
                        self.assertEqual(dest.mention in reply['content'], allowed)
                    else:
                        self.assertIn('<id:customize>', reply['content'])
                        lookup.assert_not_called()
                    i.channel.send.assert_not_called()

    async def test_card_and_language_reuse_handlers(self):
        view = await self.open(guide_click())
        for action, cog in [('card', 'CommunityLevels'), ('preferences', 'LanguagePreferences')]:
            i = guide_click(private=True)
            handler = AsyncMock()
            i.client.get_cog.return_value = N(menu_entry=handler)
            await getattr(view, action).callback(i)
            i.client.get_cog.assert_called_once_with(cog)
            handler.assert_awaited_once_with(i)


class IntroTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_welcome_and_guide_open_personalized_ephemeral_only(self):
        for name, label in (('香港', '搵隊友'), ('台灣', '揪團'), (None, '找隊友')):
            i = click()
            if name:
                i.user.roles.append(N(id=22, name='語境偏好｜' + name, managed=False,
                                      permissions=discord.Permissions.none()))
            view = MemberEntryView(welcome=True) if name else guide_payload(i)['view']
            await button(view, 'entry:intro:v2').callback(i)
            reply = i.response.send_message.await_args.kwargs
            self.assertTrue(reply['ephemeral'])
            self.assertEqual([b.label for b in reply['view'].children],
                             [label, '識新朋友' if name == '香港' else '認識新朋友',
                              '設定遊戲 ID', '俱樂部娛樂', '全部功能'])
            self.assertIn(label, reply['embed'].description)
            self.assertEqual(reply['file'].filename, 'con9sole-assistant.jpg')
            i.response.edit_message.assert_not_awaited()
            i.message.edit.assert_not_awaited()
            i.channel.send.assert_not_called()
            i.client.get_cog.assert_not_called()

    async def test_private_menu_reuses_panel_and_checks_owner_channel_and_visibility(self):
        i = click(private=True)
        with patch('cogs.menu.init_stats_db'):
            menu = Menu(i.client)
        await button(QuickBarView(menu), 'bartender:quick:intro').callback(i)
        view = i.response.edit_message.await_args.kwargs['view']
        self.assertTrue(await view.interaction_check(click(private=True)))
        for field in ('public', 'user', 'channel', 'hidden', 'server'):
            other = click(private=field != 'public')
            if field == 'user':
                other.user.id += 1
            if field == 'channel':
                other.channel_id += 1
            if field == 'hidden':
                other.permissions.view_channel = False
            if field == 'server':
                other.guild_id += 1
            self.assertFalse(await view.interaction_check(other))
            self.assertTrue(other.response.send_message.await_args.kwargs['ephemeral'])
        self.assertTrue(find_paths('使用指南', 'neutral'))
        await menu.cog_load()
        registered = [a.args[0] for a in i.client.add_view.call_args_list if isinstance(a.args[0], GuideActions)]
        self.assertEqual(len(registered), 1)
        self.assertTrue(registered[0].is_persistent())

    async def test_unverified_members_can_read_without_bypassing_verification(self):
        i = click(verified=False)
        await open_intro(i)
        reply = i.response.send_message.await_args.kwargs
        self.assertTrue(reply['ephemeral'])
        for term in ('聊天頻道打招呼', '任何一張歡迎卡', '我是人類', '用助手約局', '公會目錄'):
            self.assertIn(term, reply['embed'].description)
        for action in (reply['view'].team, reply['view'].friends, GuideActions().team):
            other = click(private=True, verified=False)
            await action.callback(other)
            self.assertTrue(other.response.send_message.await_args.kwargs['ephemeral'])
            other.client.get_cog.assert_not_called()

    async def test_unverified_private_help_uses_member_language_without_embeds(self):
        for region, action in (('香港', '撳'), ('台灣', '按')):
            with self.subTest(region=region):
                i = click(verified=False)
                i.app_permissions.embed_links = False
                i.user.roles.append(N(id=22, name='語境偏好｜' + region, managed=False,
                                      permissions=discord.Permissions.none()))
                await button(MemberEntryView(welcome=True), 'entry:intro:v2').callback(i)
                reply = i.response.send_message.await_args.kwargs
                self.assertTrue(reply['ephemeral'])
                self.assertIn('聊天頻道打招呼', reply['content'])
                self.assertIn('用助手約局', reply['content'])
                self.assertIn(f'任何一張歡迎卡{action}「我是人類」', reply['content'])

    async def test_guide_persistent_team_button_opens_actual_plan_menu_without_writes(self):
        i = click()
        plans = MagicMock(spec=SquadPlans)
        plans.menu_entry = SquadPlans.menu_entry.__get__(plans)
        i.client.get_cog.return_value = plans
        await GuideActions().team.callback(i)
        i.client.get_cog.assert_called_once_with('SquadPlans')
        reply = i.response.send_message.await_args.kwargs
        self.assertEqual(reply['embed'].title, '🎮 約一局')
        self.assertTrue(reply['ephemeral'])
        i.channel.send.assert_not_called()
        self.assertFalse(plans.mock_calls)

    async def test_routes_open_existing_panels_only_after_a_click(self):
        i = click()
        await open_intro(i)
        view = i.response.send_message.await_args.kwargs['view']
        for action, name, method in ((view.friends, 'Menu', 'club_hub_entry'),
                                     (view.games, 'Menu', 'open_entertainment_menu'),
                                     (view.children[-1], 'Menu', 'open_main_menu'),
                                     (GuideActions().card, 'CommunityLevels', 'menu_entry')):
            other = click(private=True)
            target = AsyncMock()
            other.client.get_cog.return_value = N(**{method: target})
            await action.callback(other)
            other.client.get_cog.assert_called_once_with(name)
            target.assert_awaited_once_with(other)
        with patch('features.game_id_ui.open_ids') as target:
            other = click(private=True)
            await view.ids.callback(other)
            target.assert_awaited_once_with(other)
        other = click()
        other.client.get_cog.return_value = None
        await GuideActions().card.callback(other)
        self.assertTrue(other.response.send_message.await_args.kwargs['ephemeral'])

    async def test_club_guide_covers_current_entry_points_and_privacy_in_both_formats(self):
        i = click()
        i.app_permissions.attach_files = False
        embed = guide_payload(i)['embeds'][0]
        self.assertIn('俱樂部指南', embed.title)
        self.assertIn('**@Con9sole**，從清單選取助手', embed.description)
        self.assertIn('只送出這個提及，再按「開啟主選單」', embed.description)
        self.assertIn('私人 Live Board 按「先揪人，時間再夾」', embed.description)
        for term in ('Channels & Roles', '舊版本遊戲', '聊天組隊', '我的組隊通知', '開個 Call',
                     '進行中', '5 秒', '房控選單', '120 秒', '聯絡 Helper', '比對目前遊戲',
                     '不記錄遊玩歷史', '雙方同意', '靜音'):
            self.assertIn(term, embed.description)
        for stale in ('開一個小隊 call', '吹水組隊'):
            self.assertNotIn(stale, embed.description)
        i.app_permissions.embed_links = False
        plain = guide_payload(i)['content']
        self.assertIn(embed.description, plain)
        self.assertLessEqual(len(plain.encode('utf-16-le')) // 2, 2000)

    async def test_guide_is_neutral_has_no_mentions_and_survives_missing_art_or_permissions(self):
        i = click()
        payload = guide_payload(i)
        self.assertEqual(payload['allowed_mentions'].to_dict(), {'parse': []})
        self.assertEqual({c.custom_id for c in payload['view'].children},
                         {'entry:menu:v2', 'entry:intro:v2', 'assistant:team:v1', 'assistant:card:v1',
                          'entry:games:v2', 'entry:language:v1'})
        self.assertTrue(payload['view'].is_persistent())
        self.assertIn('找隊友', payload['embeds'][0].description)
        self.assertEqual(len(payload['attachments']), 1)
        with patch('features.card_art._banner_bytes', side_effect=OSError), self.assertLogs('features.card_art'):
            self.assertEqual(guide_payload(i)['attachments'], [])
        i.app_permissions.attach_files = False
        self.assertIsNone(guide_payload(i)['embeds'][0].image.url)
        i.app_permissions.embed_links = False
        fallback = guide_payload(i)
        self.assertIn('查看會員卡', fallback['content'])
        self.assertEqual(fallback['embeds'] + fallback['attachments'], [])
        await open_intro(i)
        private = i.response.send_message.await_args.kwargs
        self.assertTrue(private['ephemeral'])
        self.assertIn('找隊友', private['content'])
        self.assertNotIn('file', private)
