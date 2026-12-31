"""Private /menu prioritization must not alter persistent cards or button identity."""
from itertools import product
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch, AsyncMock, MagicMock

import discord

from cogs.menu import Menu
from features.language_preferences import ROLE_NAMES, localize_menu
from features.menu_actions import open_quick_bar_menu
from features.menu_embeds import build_quick_bar_embed
from features.menu_views import QuickBarView
from quick_bar_fakes import interaction, member


class ResidentBar(IsolatedAsyncioTestCase):
    async def test_only_private_bar_reorders_and_keeps_the_original_callback(self):
        menu = Menu.__new__(Menu)
        menu.bot = MagicMock()
        plans = MagicMock()
        plans.tonight_entry = AsyncMock()
        menu.bot.get_cog.return_value = plans
        self.enterContext(patch('features.menu_actions.record_usage'))
        self.enterContext(patch('features.menu_actions.add_member_hint'))
        self.enterContext(patch('features.menu_actions.banner_file', return_value=None))
        mode = self.enterContext(patch('features.resident_search.feature_mode', return_value='tonight_first'))
        default = [b.item.id for b in QuickBarView(menu).children]
        for private in (True, False):
            i = interaction()
            i.client = menu.bot
            i.type = discord.InteractionType.application_command
            await open_quick_bar_menu(menu, i, ephemeral=private)
            i.response.send_message.assert_awaited_once()
            response = i.response.send_message.await_args.kwargs
            self.assertEqual(response['ephemeral'], private)
            buttons = response['view'].children
            ids = [b.item.id for b in buttons]
            self.assertNotIn('admin_tool', ids)
            self.assertEqual(ids, sorted(default, key=lambda k: k != 'tonight') if private else default)
            plans.tonight_entry.assert_not_awaited()
            if private:
                mode.assert_awaited_once_with(i, 'bar')
                click = interaction()
                click.client = menu.bot
                self.assertEqual(buttons[0].custom_id, 'bartender:quick:tonight')
                with patch.object(buttons[0].view, '_enforce_cooldown', return_value=True):
                    await buttons[0].callback(click)
                plans.tonight_entry.assert_awaited_once_with(click)
                plans.tonight_entry.reset_mock()
            else:
                self.assertEqual(mode.await_count, 1)
            i.channel.send.assert_not_called()
            i.followup.send.assert_not_called()
        self.assertEqual([b.item.id for b in QuickBarView(menu).children], default)

    async def test_private_presets_preserve_every_other_button_and_localized_copy(self):
        menu = object()
        user = member()
        first_row = ("squad_plans", "tempvc", "tonight")
        for locale in ("neutral", "hk", "tw", "conflict"):
            user.roles = [SimpleNamespace(name=name, managed=False, permissions=discord.Permissions.none())
                          for code, name in ROLE_NAMES.items() if locale in (code, "conflict")]
            default, buttons = localize_menu(user, build_quick_bar_embed(user), QuickBarView(menu, private_home=True))
            original = {b.item.id: b.to_component_dict() for b in buttons.children}
            for first, highlight, copy in product(
                (None, "tonight", "tempvc"), ("standard", *first_row), ("standard", "compact", "guide")
            ):
                with self.subTest(locale=locale, first=first, highlight=highlight, copy=copy):
                    view = QuickBarView(menu, private_home=True, tonight_first=first == "tonight",
                                        room_first=first == "tempvc", highlight=highlight)
                    embed, view = localize_menu(user, build_quick_bar_embed(user, copy_preset=copy), view)
                    self.assertEqual(embed.title, default.title)
                    self.assertIn("「今晚有空」", embed.description)
                    self.assertIn("私下睇" if locale == "hk" else "私下查看", embed.description)
                    self.assertIn(("唔" if locale == "hk" else "不") + "會自動報名或通知隊友", embed.description)
                    self.assertEqual("原卡報名" in embed.description, copy == "guide")
                    if copy == "standard":
                        self.assertEqual(embed.to_dict(), default.to_dict())
                    else:
                        self.assertLess(len(embed.description), len(default.description))
                    self.assertEqual([b.item.id for b in view.children], sorted(original, key=lambda k: k != first))
                    for b in view.children:
                        expected = original[b.item.id].copy()
                        if highlight in first_row and b.item.id in first_row:
                            style = discord.ButtonStyle.primary if highlight == b.item.id else discord.ButtonStyle.secondary
                            expected["style"] = style.value
                        self.assertEqual(b.to_component_dict(), expected)

    async def test_public_and_unknown_presets_preserve_registered_controls(self):
        user = member()
        default = build_quick_bar_embed(user).to_dict()
        self.assertIn("組隊通知與語言可在「偏好與設定」調整", default["description"])
        for invalid in ("unknown", None, []):
            self.assertEqual(build_quick_bar_embed(user, copy_preset=invalid).to_dict(), default)
        for admin in (False, True):
            public = QuickBarView(None, include_admin=admin)
            private = QuickBarView(None, include_admin=admin, private_home=True)
            self.assertEqual(any(b.item.admin_only for b in private.children), admin)
            for name in ("tonight", "tempvc", "squad_plans"):
                view = QuickBarView(None, include_admin=admin, room_first=True, highlight=name)
                self.assertEqual(view.to_components(), public.to_components())
            fallback = QuickBarView(None, include_admin=admin, private_home=True,
                                    room_first=True, tonight_first=True, highlight="unknown")
            self.assertEqual(fallback.to_components(), private.to_components())

    async def test_original_and_highlighted_controls_dispatch_same_callbacks(self):
        for name, cog, method in (("tempvc", "TempVC", "menu_entry"), ("squad_plans", "SquadPlans", "menu_entry"),
                                  ("tonight", "SquadPlans", "tonight_entry")):
            for private in (False, True):
                click = interaction()
                entry = AsyncMock()
                click.client.get_cog.return_value = SimpleNamespace(**{method: entry})
                view = QuickBarView(None, private_home=private, room_first=private, highlight=name)
                button = next(b for b in view.children if b.custom_id == f"bartender:quick:{name}")
                entry.assert_not_awaited()
                await button.callback(click)
                click.client.get_cog.assert_called_once_with(cog)
                entry.assert_awaited_once_with(click)
                click.channel.send.assert_not_called()
                click.followup.send.assert_not_called()
