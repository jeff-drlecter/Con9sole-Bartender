"""Private /menu prioritization must not alter persistent cards or button identity."""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch, AsyncMock, MagicMock

import discord

from cogs.menu import Menu
from features.menu_actions import open_quick_bar_menu
from features.menu_views import QuickBarView
from quick_bar_fakes import interaction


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
