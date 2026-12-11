"""Public squad navigation survives room/session retirement without changing actions."""
import asyncio
import unittest
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from cogs.squad_cards import CardView, FootprintView, SessionNoticeView, SquadCards
from core.card_navigation import MainMenuView
from features import squad_interest
from quick_bar_fakes import interaction


class SquadCardNavigationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = patch('config.GUILD_ID', 1)
        self.config.start()
        self.addCleanup(self.config.stop)
        self.topic = squad_interest.topic(1, 'Legacy game', 'Old mode')
        self.session = dict(id='session', game='Legacy game', interest_topic=self.topic)
        self.cog = N(lock=asyncio.Lock(), bot=MagicMock(), state={'sessions': {'20': self.session}})
        self.cog.bot.get_channel.return_value = N(id=20, category=None, members=[])

    async def test_public_card_types_open_private_menu_for_each_viewer_after_room_disappears(self):
        from cogs.menu import Menu
        from features.menu_views import QuickBarView

        views = [CardView(self.cog, '20', self.session),
                 CardView(self.cog, '20', dict(id='unknown', profile='other')),
                 FootprintView(self.cog, self.topic), FootprintView(None, None),
                 SessionNoticeView(self.cog, self.topic, 20), MainMenuView()]
        self.cog.state['sessions'].clear()
        self.cog.bot.get_channel.return_value = None
        for view in views:
            self.addCleanup(view.stop)
            buttons = [b for b in view.children if b.custom_id == 'entry:menu:v2']
            self.assertEqual(len(buttons), 1)
            self.assertTrue(view.is_persistent())
            for user_id in (10, 11):
                with self.subTest(view=type(view).__name__, user=user_id):
                    inter = interaction()
                    inter.user.id = user_id
                    inter.type = discord.InteractionType.component
                    inter.message.flags = discord.MessageFlags()
                    menu = object.__new__(Menu)
                    menu.bot = inter.client
                    inter.client.get_cog.return_value = menu
                    with patch('features.menu_actions.record_usage', new=AsyncMock()), \
                            patch('features.menu_actions.add_member_hint', new=AsyncMock()):
                        await buttons[0].callback(inter)
                    reply = inter.response.send_message.call_args.kwargs
                    self.assertTrue(reply['ephemeral'])
                    self.assertIsInstance(reply['view'], QuickBarView)
                    self.addCleanup(reply['view'].stop)
                    inter.message.edit.assert_not_awaited()
                    inter.channel.send.assert_not_called()
                    inter.response.edit_message.assert_not_awaited()
                    inter.response.send_modal.assert_not_awaited()

    async def test_recruitment_settings_remain_restricted_when_menu_is_public(self):
        view = CardView(self.cog, '20', self.session)
        self.addCleanup(view.stop)
        inter = interaction()
        inter.client.get_cog.return_value = N(open_main_menu=AsyncMock())
        await next(b for b in view.children if b.custom_id == 'entry:menu:v2').callback(inter)
        inter.client.get_cog.return_value.open_main_menu.assert_awaited_once_with(inter)
        denied = interaction()
        with patch('cogs.squad_cards.is_admin_or_helper', return_value=False):
            await view.edit(denied)
        self.assertTrue(denied.response.send_message.call_args.kwargs['ephemeral'])
        self.assertNotIn('view', denied.response.send_message.call_args.kwargs)

    async def test_ticket_prioritizes_rebooking_and_keeps_all_existing_routes(self):
        view = FootprintView(self.cog, self.topic)
        self.addCleanup(view.stop)
        rows = view.to_components()
        first = rows[0]['components'][0]
        self.assertEqual(first['label'], '📅 再約一局')
        self.assertEqual(first['style'], discord.ButtonStyle.primary.value)
        self.assertEqual(first['custom_id'], f"squad-next-plan:{self.topic['id']}")
        self.assertEqual([len(row['components']) for row in rows], [4, 4])
        self.assertEqual(len(view.children), 8)
        self.assertTrue(view.is_persistent())
        # Live room controls still lead with join/settings and do not offer a
        # misleading rebook action before the session has closed.
        live = CardView(self.cog, '20', self.session)
        self.addCleanup(live.stop)
        self.assertEqual(live.to_components()[0]['components'][0]['label'], '🎮 加入語音')
        self.assertFalse(any(b.custom_id and b.custom_id.startswith('squad-next-plan:')
                             for b in live.children))

    async def test_restart_registers_legacy_topic_ids_without_sending_or_editing_cards(self):
        bot = MagicMock()
        state = {'sessions': {}}
        with patch('cogs.squad_cards.load_json_object', return_value=state), \
                patch.object(squad_interest, 'topics', return_value=[self.topic]), \
                patch.object(SquadCards, 'tick'):
            SquadCards(bot)
        views = [call.args[0] for call in bot.add_view.call_args_list]
        ids = {b.custom_id for v in views for b in v.children}
        topic_id = self.topic['id']
        self.assertEqual(ids, {'squad-main-menu', f'squad-main-menu:{topic_id}',
                              f'squad-interest:{topic_id}', f'squad-interest-always:{topic_id}',
                              f'squad-participants:{topic_id}', f'squad-interest-roster:{topic_id}',
                              f'squad-next-plan:{topic_id}', f'squad-thanks:{topic_id}', f'squad-reunion:{topic_id}'})
        bot.get_channel.assert_not_called()
        for view in views:
            self.addCleanup(view.stop)
            self.assertTrue(view.is_persistent())
            old_menu = next(b for b in view.children if b.custom_id.startswith('squad-main-menu'))
            inter = interaction()
            menu = N(open_main_menu=AsyncMock())
            inter.client.get_cog.return_value = menu
            await old_menu.callback(inter)
            menu.open_main_menu.assert_awaited_once_with(inter)
            inter.channel.send.assert_not_called()
