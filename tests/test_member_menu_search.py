import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import config
from cogs.menu import Menu
from core.card_navigation import MAIN_MENU_ID
from features.language_preferences import ROLE_NAMES
from features.menu_search import find_paths
from features.menu_views import QuickBarView
from quick_bar_fakes import interaction


class SearchTests(unittest.TestCase):
    def test_search_uses_actual_paths_in_both_language_variants(self):
        for code in ("hk", "tw", "neutral"):
            self.assertEqual(find_paths("ＢＬＡＣＫＪＡＣＫ", code), ["俱樂部娛樂 → 21 點 Blackjack"])
            self.assertIn("21 點 Blackjack", find_paths("我想睇牌桌示範", code)[0])
            self.assertEqual(find_paths("今晚有空", code), ["今晚有空"])
            self.assertIn("會員中心", find_paths("exp", code)[0])
            self.assertIn("每日簽到頻道", find_paths("點樣簽到", code)[0])
            self.assertIn("排行榜", find_paths("邀請排行榜", code)[0])
            self.assertIn(" → ", find_paths("語言設定", code)[0])
            self.assertLessEqual(len(find_paths("排", code)), 4)

    def test_ig_is_not_an_english_word_fragment(self):
        for code in ("neutral", "hk", "tw"):
            for query in ("Teamfight Tactics", "big", "DIGITAL", "night", "fight", "FC27 Teamfight Tactics"):
                with self.subTest(code=code, query=query):
                    self.assertEqual(find_paths(query, code), [])
            for query in ("IG", "ｉＧ", "搵IG", "IG連結", "Con9sole IG", "Teamfight Tactics / ig"):
                with self.subTest(code=code, query=query):
                    self.assertEqual(find_paths(query, code), ["社群資訊 → IG"])

    def test_excludes_admin_and_navigation_and_does_not_echo(self):
        for query in ("管理工具", "調整俱樂部幣", "權限審核", "返回主選單", "!!!", "everyone", ""):
            self.assertEqual(find_paths(query, "hk"), [])


class SearchInteractionTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_registered_button_opens_modal_and_replies_only_to_sender(self):
        with patch("cogs.menu.init_stats_db"):
            cog = Menu(MagicMock())
        view = QuickBarView(cog)
        button = next(b for b in view.children if b.item.id == "menu_search")
        for query, expected in (("２１點", "21 點 Blackjack"), ("<@123456789>", "找不到")):
            inter = interaction()
            await button.callback(inter)
            inter.response.send_modal.assert_awaited_once()
            modal = inter.response.send_modal.await_args.args[0]
            modal.query._value = query
            sub = interaction()
            await modal.on_submit(sub)
            reply = sub.response.send_message.await_args
            self.assertIn(expected, reply.args[0])
            self.assertNotIn(query, reply.args[0])
            self.assertTrue(reply.kwargs["ephemeral"])
            self.assertFalse(reply.kwargs["allowed_mentions"].to_dict()["parse"])
            nav = reply.kwargs["view"]
            button_ids = {b.custom_id for b in nav.children}
            self.assertIn("bartender:quick:menu_search", button_ids)
            self.assertEqual("bartender:quick:entertainment" in button_ids, query == "２１點")
            self.assertNotIn("bartender:quick:admin_tool", button_ids)
            if query == "２１點":
                category = next(b for b in nav.children if b.item.id == "entertainment")
                cog.open_entertainment_menu = AsyncMock()
                await category.callback(interaction())
                cog.open_entertainment_menu.assert_awaited_once()
            home = next(b for b in nav.children if b.custom_id == MAIN_MENU_ID)
            cog.open_main_menu = AsyncMock()
            back = interaction()
            back.guild_id = config.GUILD_ID
            back.client.get_cog.return_value = cog
            await home.callback(back)
            cog.open_main_menu.assert_awaited_once_with(back)
            sub.client.get_cog.assert_not_called()
            inter.channel.send.assert_not_called()

    async def test_member_can_open_private_destination_from_the_result(self):
        with patch("cogs.menu.init_stats_db"):
            cog = Menu(MagicMock())
        search = next(b for b in QuickBarView(cog).children if b.item.id == "menu_search")
        cases = (
            ("hk", "我想搵隊友", "bartender:quick:squad_plans", "SquadPlans"),
            ("tw", "我想找隊友", "bartender:quick:squad_plans", "SquadPlans"),
            ("neutral", "公會", "bartender:quick:guild_cards", "CommunityDirectory"),
            ("tw", "每日任務", "bartender:entertainment:daily_bar", "DailyBar"),
            ("hk", "/daily_bar", "bartender:entertainment:daily_bar", "DailyBar"),
        )
        for code, query, custom_id, cog_name in cases:
            with self.subTest(code=code, query=query):
                opened = interaction()
                await search.callback(opened)
                modal = opened.response.send_modal.await_args.args[0]
                modal.query._value = query
                submitted = interaction()
                if code in ROLE_NAMES:
                    submitted.user.roles = [SimpleNamespace(
                        name=ROLE_NAMES[code], managed=False, permissions=SimpleNamespace(value=0)
                    )]
                await modal.on_submit(submitted)
                reply = submitted.response.send_message.await_args
                self.assertTrue(reply.kwargs["ephemeral"])
                self.assertFalse(reply.kwargs["allowed_mentions"].to_dict()["parse"])
                submitted.client.get_cog.assert_not_called()
                buttons = {b.custom_id: b for b in reply.kwargs["view"].children}
                self.assertEqual(set(buttons), {custom_id, MAIN_MENU_ID, "bartender:quick:menu_search"})

                self.assertIn(buttons[custom_id].label, reply.args[0])
                clicked = interaction(user=submitted.user)
                action = AsyncMock()
                clicked.client.get_cog.return_value.menu_entry = action
                await buttons[custom_id].callback(clicked)
                clicked.client.get_cog.assert_called_once_with(cog_name)
                action.assert_awaited_once_with(clicked)
