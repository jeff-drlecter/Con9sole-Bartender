"""The resident mode can reorder existing private shortcuts only."""
from datetime import datetime, timezone
from types import SimpleNamespace as N
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import config
from features.bar_navigation import BarNavigation
from features.club_hub import open_hub
from features.menu_views import QuickBarView
from private_ui_fakes import attach
from quick_bar_fakes import interaction, member


class ResidentClubTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.mode = self.enterContext(patch('features.resident_search.feature_mode', new=AsyncMock(), create=True))
        self.bot = MagicMock()
        self.plans = N(bot=self.bot, book=MagicMock())
        self.plans.book.clock.return_value = 100
        self.plans.book.all.return_value = []
        self.bot.get_cog.side_effect = {'SquadPlans': self.plans, 'Menu': N(bot=self.bot, open_info_menu=AsyncMock())}.get

    def click(self, uid=10):
        i = interaction(member(uid))
        i.client = self.bot
        i.guild_id = i.guild.id = config.GUILD_ID
        i.user.pending = False
        i.user.display_name = 'Fixture'
        i.user.joined_at = datetime.now(timezone.utc)
        i.user.roles = [N(id=config.VERIFIED_ROLE_ID, name='Verified', managed=True)]
        i.channel.category = N(name='⚽｜EA SPORTS FC')
        i.channel.permissions_for.return_value = discord.Permissions.all()
        i.type = discord.InteractionType.component
        i.message.flags = discord.MessageFlags(ephemeral=True)
        i.message.interaction_metadata = N(user=i.user)
        return attach(i)

    async def test_only_mine_moves_and_opens_the_existing_private_list(self):
        panels = []
        for mode in ('standard', 'mine_first'):
            self.mode.return_value = mode
            i = self.click()
            i.message.flags.ephemeral = False
            await open_hub(i)
            self.mode.assert_awaited_with(i, 'club')
            i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            i.message.edit.assert_not_awaited()
            result = i.edit_original_response.await_args.kwargs
            self.assertEqual(result['allowed_mentions'].to_dict(), {'parse': []})
            view = result['view']
            self.assertEqual(view.starter.style, discord.ButtonStyle.primary)
            self.assertEqual(view.live.style, discord.ButtonStyle.secondary)
            rows = [[b['label'] for b in row['components']] for row in view.to_components()]
            panels.append((result['content'], rows))
            self.assertTrue(all(b.view is view and not b.disabled for b in view.children))
            self.assertFalse(await view.interaction_check(self.click(11)))
            click = self.click()
            self.assertTrue(await view.interaction_check(click))
            await view.mine.callback(click)
            self.assertTrue(click.edit_original_response.await_args.kwargs['view'].mine)
            click.response.defer.assert_awaited_once_with(ephemeral=True)
            for action in (i, click):
                action.channel.send.assert_not_called()
                action.followup.send.assert_not_awaited()
                action.response.send_message.assert_not_awaited()
                action.user.send.assert_not_called()
        (text, standard), (new_text, promoted) = panels
        self.assertEqual(text, new_text)
        self.assertEqual(standard[3][0], '我的約局')
        self.assertEqual(promoted, [['我的約局', *standard[0]], *standard[1:3], standard[3][1:]])
        self.assertEqual({call[0] for call in self.plans.book.method_calls}, {'all', 'clock'})

    async def test_role_revoked_while_resolving_mode(self):
        async def revoke(i, feature):
            self.assertTrue(i.response.is_done())
            i.guild.fetch_member.assert_not_awaited()
            i.user.roles = []
            return 'mine_first'

        self.mode.side_effect = revoke
        i = self.click()
        await open_hub(i)
        i.guild.fetch_member.assert_awaited_once_with(i.user.id)
        result = i.edit_original_response.await_args.kwargs
        self.assertNotIn('view', result)
        self.assertNotIn(i.user.display_name, result['content'])

    async def test_private_bar_keeps_expiry_and_same_message_return(self):
        self.mode.return_value = 'mine_first'
        i = self.click()
        i.channel.category = None
        bar = BarNavigation(i)
        menu = QuickBarView(self.bot.get_cog('Menu'), private_home=True)
        bar.bind_home(menu)
        await next(b for b in menu.children if b.item.id == 'club_hub').callback(i)
        i.response.defer.assert_awaited_once_with()
        view = i.edit_original_response.await_args.kwargs['view']
        self.assertIs(bar.current, view)
        self.assertNotIn(view.guided, view.children)
        self.assertEqual(view.to_components()[0]['components'][0]['label'], '我的約局')
        view.actions_until = 0
        expired = self.click()
        expired.data = {'custom_id': view.mine.custom_id}
        self.assertFalse(await view.interaction_check(expired))
        self.assertTrue(expired.response.send_message.await_args.kwargs['ephemeral'])
        back = next(b for b in view.children if b.custom_id == view.bar_back_id)
        with patch('features.menu_actions.open_quick_bar_menu', new=AsyncMock()) as home:
            wrong = self.click()
            wrong.message.id += 1
            wrong.data = {'custom_id': back.custom_id}
            await back.callback(wrong)
            home.assert_not_awaited()
            wrong.edit_original_response.assert_not_awaited()

            click = self.click()
            click.data = {'custom_id': back.custom_id}
            self.assertTrue(await view.interaction_check(click))
            await back.callback(click)
            home.assert_awaited_once_with(self.bot.get_cog('Menu'), click, ephemeral=True, bar=bar)
