import unittest
from unittest.mock import MagicMock

from quick_bar_fakes import member

from data.menu_registry import LEGACY_HOME_MENU_ITEMS, LEGACY_QUICK_MENU_ITEMS
from features.drink_views import DrinkCollectionView, DrinkResultView
from features.menu_embeds import build_quick_bar_embed
from features.menu_views import HomeMenuView, LegacyMenuView, QuickBarView, SectionMenuView


class MenuTests(unittest.IsolatedAsyncioTestCase):
    async def test_main_menu_has_five_rows_with_member_and_entertainment_sections(self):
        view = QuickBarView(MagicMock())
        self.assertEqual(
            [(b.label, b.row) for b in view.children],
            [
                ("搵隊友／約局", 0), ("開房／房控", 0), ("今晚有空", 0),
                ("公會列表", 1),
                ("俱樂部娛樂", 1), ("會員中心", 1),
                ("遊戲情報", 2), ("社群資訊", 2), ("搜尋功能", 2),
                ("我的俱樂部", 3), ("搵 Helper", 3), ("偏好同設定", 3),
                ("第一次使用？", 4),
            ],
        )
        self.assertTrue(view.is_persistent())
        self.assertEqual(len(build_quick_bar_embed(member()).fields), 0)

    async def test_member_more_menu_hides_admin_but_retains_collections(self):
        view = HomeMenuView(MagicMock())
        ids = {b.custom_id for b in view.children}
        self.assertNotIn("bartender:home:admin_tool", ids)
        self.assertIn("bartender:home:records", ids)
        self.assertIn("bartender:home:social", ids)
        self.assertIn("bartender:home:entertainment", ids)
        self.assertIn("bartender:home:info", ids)
        self.assertIn(
            "bartender:home:admin_tool",
            {
                b.custom_id
                for b in HomeMenuView(MagicMock(), include_admin=True).children
            },
        )

    async def test_old_menu_button_ids_remain_routable(self):
        cog = MagicMock()
        for layer, items, new in (
            ("quick", LEGACY_QUICK_MENU_ITEMS, QuickBarView(cog, include_admin=True)),
            ("home", LEGACY_HOME_MENU_ITEMS, HomeMenuView(cog, include_admin=True)),
        ):
            registered = {b.custom_id for b in new.children} | {
                b.custom_id for b in LegacyMenuView(cog, layer).children
            }
            for item in items:
                self.assertIn(f"bartender:{layer}:{item.id}", registered)

    async def test_collection_and_result_navigation_fit_discord_rows(self):
        views = [
            DrinkCollectionView(owner_id=10, guild=None, target_user=member()),
            DrinkResultView(),
        ]
        for view in views:
            for row in range(5):
                self.assertLessEqual(
                    sum(1 for button in view.children if button.row == row), 5
                )
        self.assertTrue(views[1].is_persistent())

    async def test_navigation_and_primary_actions_are_not_blocked_by_menu_cooldown(
        self,
    ):
        from unittest.mock import AsyncMock
        from quick_bar_fakes import interaction

        menu = MagicMock()
        menu.enforce_menu_button_cooldown = AsyncMock(return_value=False)
        team = MagicMock(menu_entry=AsyncMock())
        i = interaction()
        i.client.get_cog.return_value = team
        view = QuickBarView(menu)
        button = next(button for button in view.children if button.item.id == "squad_plans")
        await view.handle_item(i, button.item)
        team.menu_entry.assert_awaited_once_with(i)
        menu.enforce_menu_button_cooldown.assert_not_awaited()

    async def test_ranking_buttons_route_without_activity_cooldown(self):
        from unittest.mock import AsyncMock
        from quick_bar_fakes import interaction
        menu = MagicMock()
        menu.enforce_menu_button_cooldown = AsyncMock(return_value=False)
        levels = MagicMock(menu_entry=AsyncMock(), leaderboard_entry=AsyncMock(), weekly_entry=AsyncMock())
        for view, item_id, method in (
            (SectionMenuView(menu, "records"), "community_rank", "menu_entry"),
            (SectionMenuView(menu, "rankings"), "community_leaderboard", "leaderboard_entry"),
            (SectionMenuView(menu, "rankings"), "community_weekly", "weekly_entry"),
        ):
            i = interaction()
            i.client.get_cog.return_value = levels
            button = next(b for b in view.children if b.item.id == item_id)
            await view.handle_item(i, button.item)
            getattr(levels, method).assert_awaited_once_with(i)
            i.client.get_cog.assert_called_with("CommunityLevels")
        menu.enforce_menu_button_cooldown.assert_not_awaited()
