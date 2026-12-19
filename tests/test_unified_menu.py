import unittest

import discord
from unittest.mock import AsyncMock, MagicMock, patch

from cogs.menu import Menu
from data.menu_registry import PREVIOUS_HOME_MENU_ITEMS, RETIRED_SECTION_ITEMS, SECTION_MENU_ITEMS
from features.menu_views import HomeMenuView, LegacyMenuView, QuickBarView, SectionMenuView
from quick_bar_fakes import interaction


class UnifiedMenuTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_home_and_sections_replace_art_in_one_panel(self):
        cog = Menu(MagicMock())
        cog.record_usage = AsyncMock()
        inter = interaction()
        inter.app_permissions = discord.Permissions(attach_files=True)
        with patch("features.menu_actions.record_usage", new=AsyncMock()), \
                patch("features.menu_actions.add_member_hint", new=AsyncMock()):
            await cog.open_main_menu(inter)
        home = inter.response.send_message.await_args.kwargs
        self.assertTrue(home["ephemeral"])
        self.assertEqual(home["file"].filename, "con9sole-classic.jpg")
        self.assertEqual(home["embed"].image.url, "attachment://con9sole-classic.jpg")

        inter.type = discord.InteractionType.component
        inter.message.flags = discord.MessageFlags(ephemeral=True)
        for section, style in (("entertainment", "arcade"), ("social", "coast"), ("info", None)):
            inter.response.is_done.return_value = False
            await cog._open_section(inter, section)
            panel = inter.response.edit_message.await_args.kwargs
            if style:
                banner, = panel["attachments"]
                self.assertEqual(banner.filename, f"con9sole-{style}.jpg")
                self.assertEqual(panel["embed"].image.url, f"attachment://{banner.filename}")
            else:
                self.assertEqual(panel["attachments"], [])
                self.assertNotIn("image", panel["embed"].to_dict())
        inter.channel.send.assert_not_called()

    async def test_helper_replaces_illustrated_private_menu_even_on_access_loss(self):
        from core.private_source import SourceUnavailable
        cog = Menu(MagicMock())
        for denied in (False, True):
            inter = interaction()
            inter.type = discord.InteractionType.component
            inter.message.flags = discord.MessageFlags(ephemeral=True)
            resolve = AsyncMock(return_value=(inter.user, None, None),
                                side_effect=SourceUnavailable() if denied else None)
            with patch("core.newcomer_routes.Source.resolve", resolve), \
                    patch("core.newcomer_routes.support_destination", new=AsyncMock(return_value=None)):
                await cog.open_support_menu(inter)
            panel = inter.edit_original_response.await_args.kwargs
            self.assertEqual(panel["attachments"], [])
            self.assertIsNone(panel["embed"])
            self.assertEqual(panel["view"] is None, denied)
            inter.channel.send.assert_not_called()

    async def test_previous_deployed_ids_and_each_section_remain_persistent(self):
        cog = MagicMock()
        home = HomeMenuView(cog, include_admin=True)
        legacy = LegacyMenuView(cog, 'home')
        registered = {b.custom_id for v in (home, legacy) for b in v.children}
        for item in PREVIOUS_HOME_MENU_ITEMS:
            self.assertIn(f'bartender:home:{item.id}', registered)
        self.assertIn('bartender:home:public_explore', registered)
        for section in SECTION_MENU_ITEMS:
            view = SectionMenuView(cog, section)
            self.assertTrue(view.is_persistent())
            self.assertIn('返回主選單', {b.label for b in view.children})
            for row in range(5):
                self.assertLessEqual(sum(b.row == row for b in view.children), 3)
            view.stop()
        home.stop(); legacy.stop()

    async def test_moved_controls_keep_old_ids_and_settings_share_one_page(self):
        cog = MagicMock()
        for section, retired in RETIRED_SECTION_ITEMS.items():
            view = LegacyMenuView(cog, section)
            self.assertEqual({b.custom_id for b in view.children},
                             {f'bartender:{section}:{item.id}' for item in retired})
            self.assertTrue(view.is_persistent())
        settings = SectionMenuView(cog, 'info')
        self.assertEqual({b.item.id for b in settings.children}, {
            'language', 'customize', 'squad_subscriptions', 'news_channels',
            'intelligence_settings', 'quick_bar',
        })

    async def test_staff_shortcut_on_private_home_and_denied_after_role_loss(self):
        cog = MagicMock()
        view = QuickBarView(cog, include_admin=True)
        admin = next(b for b in view.children if b.item.id == 'admin_tool')
        self.assertEqual(admin.row, 4)
        self.assertFalse(any(b.item.admin_only for b in QuickBarView(cog).children))
        inter = interaction()
        cog.open_admin_tool_from_button = AsyncMock()
        await view.handle_item(inter, admin.item)
        cog.open_admin_tool_from_button.assert_not_awaited()
        self.assertTrue(inter.response.send_message.call_args.kwargs['ephemeral'])

    async def test_category_and_back_routes_bypass_activity_cooldown(self):
        menu = MagicMock()
        menu.enforce_menu_button_cooldown = AsyncMock(return_value=False)
        menu.open_records_menu = AsyncMock()
        menu.open_main_menu = AsyncMock()
        view = HomeMenuView(menu)
        inter = interaction()
        await view.handle_item(inter, next(b.item for b in view.children if b.item.id == 'records'))
        menu.open_records_menu.assert_awaited_once_with(inter)
        section = SectionMenuView(menu, 'records')
        await section.handle_item(inter, next(b.item for b in section.children if b.item.id == 'quick_bar'))
        menu.open_main_menu.assert_awaited_once_with(inter)
        menu.enforce_menu_button_cooldown.assert_not_awaited()
        view.stop(); section.stop()

    async def test_open_section_reads_only_and_customize_does_not_assign_roles(self):
        cog = MagicMock()
        cog.record_usage = AsyncMock()
        inter = interaction()
        with patch('features.menu_actions.send_or_followup', new=AsyncMock()) as send:
            await Menu._open_section(cog, inter, 'records')
            self.assertTrue(send.call_args.kwargs['ephemeral'])
            self.assertIsInstance(send.call_args.kwargs['view'], SectionMenuView)
            await Menu.open_customize_menu(cog, inter)
            self.assertIn('<id:customize>', send.call_args.kwargs['content'])
        inter.user.add_roles.assert_not_called()
        inter.user.remove_roles.assert_not_called()
        inter.client.get_cog.assert_not_called()

    async def test_missing_feature_has_safe_return_without_activity_side_effect(self):
        view = SectionMenuView(MagicMock(), 'records')
        inter = interaction()
        inter.client.get_cog.return_value = None
        with patch('features.menu_views.send_or_followup', new=AsyncMock()) as send:
            await view.handle_item(inter, next(b.item for b in view.children if b.item.id == 'drink_collection'))
            self.assertIsInstance(send.call_args.kwargs['view'], QuickBarView)
            self.assertTrue(send.call_args.kwargs['ephemeral'])
        view.stop()

    async def test_entertainment_order_and_member_records_are_reachable(self):
        menu = MagicMock()
        entertainment = SectionMenuView(menu, 'entertainment')
        self.assertEqual([(b.item.id, b.row) for b in entertainment.children], [
            ('daily_bar', 0), ('bar_order', 0), ('club_games', 1), ('blackjack', 1), ('dice_duel', 1), ('drink', 2), ('drink_gift', 2),
            ('cheers', 3), ('cheers_target', 3), ('confession', 4), ('quick_bar', 4),
        ])
        self.assertEqual({b.item.id for b in SectionMenuView(menu, 'records').children}, {
            'community_rank', 'rankings', 'drink_collection', 'drink_stats', 'titles', 'weekly_recap', 'anniversary', 'card_style', 'quick_bar',
        })
        self.assertTrue({'invite', 'instagram', 'threads', 'help'} <= {
            b.item.id for b in SectionMenuView(menu, 'social').children if hasattr(b, 'item')})

    async def test_real_menu_entry_to_entertainment_member_rankings_and_back(self):
        from types import SimpleNamespace as N
        from features.language_preferences import ROLE_NAMES
        import discord
        for code in ('hk', 'tw', 'neutral', 'conflict'):
            with self.subTest(code=code), patch('cogs.menu.init_stats_db'):
                cog = Menu(MagicMock())
                cog.record_usage = AsyncMock()
                inter = interaction()
                codes = ('hk', 'tw') if code == 'conflict' else () if code == 'neutral' else (code,)
                inter.user.roles = [N(id=123, name=ROLE_NAMES[c], managed=False, permissions=discord.Permissions.none()) for c in codes]
                with patch('features.menu_actions.record_usage', new=AsyncMock()), patch('features.menu_actions.add_member_hint', new=AsyncMock()):
                    await cog.open_main_menu(inter)
                    home = inter.response.send_message.call_args.kwargs['view']
                    inter.response.is_done.return_value = False
                    await next(b for b in home.children if b.item.id == 'entertainment').callback(inter)
                    panel = inter.response.send_message.call_args.kwargs
                    self.assertTrue(panel['ephemeral'])
                    self.assertEqual(panel['embed'].title, '🎲 俱樂部娛樂')
                    expected_copy = ('買大細／圍骰、21 點、鬥大點數、飲一杯、請人飲' if code == 'hk'
                                     else '猜大小／圍骰、21 點、鬥大點數、喝一杯、請客喝一杯')
                    self.assertIn(expected_copy, panel['embed'].description)
                    games = panel['view']
                    self.assertEqual(next(b.label for b in games.children if b.item.id == 'club_games'),
                                     '買大細／圍骰' if code == 'hk' else '猜大小／圍骰')
                    self.assertEqual(next(b.label for b in games.children if b.item.id == 'cheers_target'),
                                     '幫人加油' if code == 'hk' else '幫別人加油')
                    inter.response.is_done.return_value = False
                    await next(b for b in games.children if b.item.id == 'quick_bar').callback(inter)
                    self.assertIsInstance(inter.response.send_message.call_args.kwargs['view'], QuickBarView)
                    inter.response.is_done.return_value = False
                    await next(b for b in home.children if b.item.id == 'records').callback(inter)
                    records = inter.response.send_message.call_args.kwargs['view']
                    inter.response.is_done.return_value = False
                    await next(b for b in records.children if b.item.id == 'rankings').callback(inter)
                    self.assertEqual(inter.response.send_message.call_args.kwargs['view'].layer, 'rankings')
                inter.user.add_roles.assert_not_called()
                inter.user.remove_roles.assert_not_called()

    async def test_restart_registers_removed_actions_and_latest_invite_route(self):
        with patch('cogs.menu.init_stats_db'):
            cog = Menu(MagicMock())
        await cog.cog_load()
        registered = {b.custom_id: b for call in cog.bot.add_view.call_args_list for b in call.args[0].children}
        for custom_id in ('bartender:quick:club_games', 'bartender:home:invite',
                          'bartender:social:cheers', 'bartender:social:cheers_target', 'bartender:social:confession',
                          'bartender:entertainment:club_games'):
            self.assertIn(custom_id, registered)
        self.assertEqual(registered['bartender:home:invite'].item.cog, 'Invites')
        inter = interaction()
        dice = MagicMock(games_entry=AsyncMock())
        inter.client.get_cog.return_value = dice
        await registered['bartender:quick:club_games'].callback(inter)
        dice.games_entry.assert_awaited_once_with(inter)
