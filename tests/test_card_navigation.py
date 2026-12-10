import asyncio
import unittest
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

import config
from cogs.invites import AdminInviteView, BoardView, InviteView
from cogs.member_entry import MemberEntry
from cogs.menu import Menu
from cogs.teams import CancelledTeamView, TeamView
from core.card_navigation import MAIN_MENU_ID
from features.drink_views import MemberCardView
from quick_bar_fakes import interaction


class CardNavigationTests(unittest.IsolatedAsyncioTestCase):
    async def test_guild_message_command_survives_reload_and_opens_private_viewer_menu(self):
        guild = discord.Object(id=config.GUILD_ID)
        async with commands.Bot(command_prefix='!', intents=discord.Intents.none()) as bot:
            name = '開主選單'
            kind = discord.AppCommandType.message
            for _ in range(2):
                await bot.add_cog(MemberEntry(bot))
                command = bot.tree.get_command(name, guild=guild, type=kind)
                self.assertIsNotNone(command)
                self.assertIsNone(bot.tree.get_command(name, type=kind))
                self.assertEqual(command.to_dict(bot.tree)['type'], kind.value)
                inter = interaction(can_send=False)
                inter.guild_id = config.GUILD_ID
                inter.type = discord.InteractionType.application_command
                menu = object.__new__(Menu)
                menu.bot = inter.client
                inter.client.get_cog.return_value = menu
                target = N(channel=inter.channel, author=N(id=77), components=[])
                with patch.object(discord.Client, 'user', new=target.author), \
                        patch('features.menu_actions.record_usage', new=AsyncMock()), \
                        patch('features.menu_actions.add_member_hint', new=AsyncMock()):
                    await command.callback(inter, target)
                reply = inter.response.send_message.await_args.kwargs
                self.assertTrue(reply['ephemeral'])
                self.assertIsNotNone(reply['view'])
                reply['view'].stop()
                inter.response.edit_message.assert_not_awaited()
                inter.channel.send.assert_not_called()
                await bot.remove_cog('MemberEntry')
                self.assertIsNone(bot.tree.get_command(name, guild=guild, type=kind))

    async def test_message_menu_rejects_wrong_source_or_inaccessible_channel(self):
        bot = N(user=N(id=77))
        cog = MemberEntry(bot)
        for author, channel, guild, visible in (
            (32, 100, config.GUILD_ID, True), (77, 200, config.GUILD_ID, True),
            (77, 100, None, True), (77, 100, config.GUILD_ID, False),
        ):
            with self.subTest(author=author, channel=channel, guild=guild, visible=visible):
                inter = interaction()
                inter.guild_id = guild
                inter.channel.permissions_for.return_value = discord.Permissions(view_channel=visible)
                await cog.message_menu.callback(inter, N(author=N(id=author), channel=N(id=channel)))
                inter.client.get_cog.assert_not_called()
                self.assertTrue(inter.response.send_message.await_args.kwargs['ephemeral'])

    async def test_game_home_dispatches_after_timeout_and_restart_for_current_viewer(self):
        from discord.ui.view import ViewStore
        from features.club_games_ui import FinishedGame

        async def startup():
            store = ViewStore(MagicMock())
            bot = MagicMock()
            bot.add_view.side_effect = store.add_view
            await MemberEntry(bot).cog_load()
            return store

        store = await startup()
        game = FinishedGame(8, 'blackjack_entry')
        key = next(button.custom_id for button in game.children if '主選單' in button.label)
        store.add_view(game, message_id=500)
        game.stop()
        for dispatcher in (store, await startup()):
            for visible in (True, False):
                inter = interaction()
                inter.user.id = 77  # viewer of a spectator receipt, not the player
                inter.guild_id = config.GUILD_ID
                inter.data = {}
                inter.channel.permissions_for.return_value = discord.Permissions(view_channel=visible)
                handled = asyncio.Event()
                menu = N(open_main_menu=AsyncMock(side_effect=lambda *_: handled.set()))
                inter.client.get_cog.return_value = menu
                inter.response.send_message.side_effect = lambda *a, **kw: handled.set()
                dispatcher.dispatch_view(2, key, inter)
                await asyncio.wait_for(handled.wait(), timeout=2)
                if visible:
                    menu.open_main_menu.assert_awaited_once_with(inter)
                else:
                    menu.open_main_menu.assert_not_awaited()
                    self.assertTrue(inter.response.send_message.await_args.kwargs["ephemeral"])

    async def test_closed_team_allows_navigation_only(self):
        cog = MagicMock()
        view = TeamView(cog, N(cancelled=True))
        self.addCleanup(view.stop)
        for custom_id in ('teams:join_now', MAIN_MENU_ID):
            inter = interaction()
            inter.data = dict(custom_id=custom_id)
            self.assertEqual(await view.interaction_check(inter), custom_id == MAIN_MENU_ID)
        for card, menu_id in ((view, MAIN_MENU_ID), (CancelledTeamView(cog), 'teams:cancelled:menu'),
                              (MemberCardView(), MAIN_MENU_ID), (InviteView(cog), MAIN_MENU_ID),
                              (BoardView(cog), MAIN_MENU_ID), (AdminInviteView(cog), MAIN_MENU_ID)):
            self.addCleanup(card.stop)
            self.assertEqual(sum(b.custom_id == menu_id for b in card.children), 1)
