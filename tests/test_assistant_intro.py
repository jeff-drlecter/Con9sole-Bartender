"""Offline Discord component replays for the public guide and private introduction."""
import unittest
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import config
from cogs.member_entry import MemberEntryView
from cogs.menu import Menu
from cogs.squad_plans import SquadPlans
from features.assistant_intro import GuideActions, guide_payload, open_intro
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
                         {'entry:menu:v2', 'entry:intro:v2', 'assistant:team:v1', 'assistant:card:v1'})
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
