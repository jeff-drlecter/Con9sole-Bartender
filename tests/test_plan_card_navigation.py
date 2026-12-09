"""Public plan navigation remains personal across all lifecycle states."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import config
from core.card_navigation import MainMenuButton, MainMenuView
from cogs.squad_plans import AssemblyView, PlanEntry, PlanView, SquadPlans
from features.squad_plans import PlanBook


class PlanCardNavigationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.now = 10000
        self.path = Path(tmp.name) / 'plans.json'
        self.book = PlanBook(self.path, clock=lambda: self.now)
        self.guild = N(id=config.GUILD_ID)
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.id, self.channel.guild = 20, self.guild
        perms = discord.Permissions.none()
        perms.view_channel = perms.read_message_history = True
        self.channel.permissions_for.return_value = perms
        self.bot = N(user=N(id=9), add_view=MagicMock())
        self.cog = N(book=self.book, bot=self.bot, lock=asyncio.Lock(),
                     delivery=MagicMock(), tick=MagicMock())
        self.menu = N(open_main_menu=AsyncMock())
        p = self.book.create(guild=config.GUILD_ID, channel=20, owner=1, game='FC', mode='Clubs',
                             start=11000, party=1, capacity=4, assembly_host=True)
        self.key = p['id']
        self.book.publish(self.key, 100)

    def interaction(self, uid):
        return N(user=N(id=uid, roles=[]), guild=self.guild, guild_id=self.guild.id,
                 channel=self.channel, channel_id=self.channel.id, message=N(id=100),
                 client=N(get_cog=lambda name: self.menu if name == 'Menu' else None),
                 response=N(send_message=AsyncMock()), followup=N(send=AsyncMock()))

    def navigation(self, view):
        buttons = [b for b in view.children if b.custom_id == 'entry:menu:v2']
        self.assertEqual(len(buttons), 1)
        self.assertIsInstance(buttons[0], MainMenuButton)
        self.assertFalse(buttons[0].disabled)
        self.assertTrue(view.is_persistent())
        return buttons[0]

    async def test_every_status_allows_each_viewer_not_only_host_or_verified_players(self):
        saved = self.path.read_bytes()
        for status in ('open', 'due', 'gathering', 'live', 'expired', 'ended',
                       'cancelled', 'history', 'started'):
            plan = dict(self.book.get(self.key), status=status)
            if status in ('gathering', 'live'):
                plan['voice'] = 300
            for cls in (PlanView, AssemblyView):
                with self.subTest(status=status, surface=cls.__name__):
                    view = cls(self.cog, plan)
                    navigation = self.navigation(view)
                    for uid in (1, 42):
                        actor = self.interaction(uid)
                        await navigation.callback(actor)
                        self.menu.open_main_menu.assert_awaited_with(actor)
                        actor.response.send_message.assert_not_awaited()
        self.assertEqual(self.path.read_bytes(), saved)
        self.channel.send.assert_not_called()

    async def test_public_panel_and_reloaded_terminal_card_keep_navigation(self):
        self.navigation(PlanEntry(self.cog))
        self.now = 11000
        self.book.expire()
        self.book.assembly_receipt(self.key, 1, 'due', None, 'sending')
        self.book.assembly_receipt(self.key, 1, 'due', 'sending', 'sent', message=101)
        self.now = 100000
        self.book.expire()
        self.cog.book = PlanBook(self.path, clock=lambda: self.now)
        self.assertEqual(self.cog.book.get(self.key)['status'], 'expired')
        await SquadPlans.cog_load(self.cog)
        views = {c.kwargs.get('message_id'): c.args[0] for c in self.bot.add_view.call_args_list}
        self.navigation(views[100])
        self.navigation(views[101])
        self.assertEqual([b.custom_id for b in views[101].children], ['entry:menu:v2'])
        self.channel.fetch_message.assert_not_called()
        self.channel.send.assert_not_called()

    async def test_historic_expired_roster_button_offers_menu_without_changing_public_card(self):
        self.now = 100000
        self.book.expire()
        plan = self.book.get(self.key)
        saved = self.path.read_bytes()
        old = PlanView(self.cog, plan)
        # Simulate the existing pre-change card: only the old roster custom ID is clicked.
        manage = next(b for b in old.children if b.custom_id == f'plan:{self.key}:manage')
        actor = self.interaction(42)
        with patch('cogs.squad_plans.can_read', return_value=True):
            await manage.callback(actor)
        result = actor.response.send_message.await_args.kwargs
        self.assertTrue(result['ephemeral'])
        self.assertEqual(result['allowed_mentions'].to_dict(), {'parse': []})
        self.assertIsInstance(result['view'], MainMenuView)
        await self.navigation(result['view']).callback(actor)
        self.menu.open_main_menu.assert_awaited_once_with(actor)
        self.assertEqual(self.path.read_bytes(), saved)
        self.channel.send.assert_not_called()

    async def test_navigation_still_checks_current_channel_visibility(self):
        view = PlanView(self.cog, self.book.get(self.key))
        self.channel.permissions_for.return_value.view_channel = False
        actor = self.interaction(42)
        await self.navigation(view).callback(actor)
        self.menu.open_main_menu.assert_not_awaited()
        self.assertTrue(actor.response.send_message.await_args.kwargs['ephemeral'])

    async def test_terminal_refresh_keeps_menu_without_new_post_or_ping(self):
        self.now = 100000
        self.book.expire()
        message = N(author=self.bot.user, content='', edit=AsyncMock())
        self.channel.fetch_message = AsyncMock(return_value=message)
        self.bot.get_channel = lambda _: self.channel
        self.bot.get_cog = lambda _: None
        self.assertTrue(await SquadPlans.refresh_card(self.cog, self.book.get(self.key)))
        update = message.edit.await_args.kwargs
        self.navigation(update['view'])
        self.assertEqual(update['allowed_mentions'].to_dict(), {'parse': []})
        self.channel.send.assert_not_called()
