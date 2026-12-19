import asyncio
from datetime import datetime, timedelta, timezone
from itertools import permutations
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import config
from cogs.daily_checkin import DailyCheckin
from cogs.menu import Menu
from core.sqlite_storage import connect_sqlite
from features.bar_order import puzzle
from features.daily_checkin import CheckinStore
from features.language_preferences import ROLE_NAMES
from features.menu_search import MenuSearchModal
from features.menu_views import SectionMenuView
from quick_bar_fakes import interaction


class Orders(unittest.TestCase):
    def test_unique_solution_all_permutations_and_options(self):
        positions = set()
        for seed in range(0, 200_000_000, 999_983):
            game = puzzle(seed)
            self.assertEqual(game, puzzle(seed))
            self.assertEqual(len(set(game.choices)), 3)
            self.assertEqual(len(set(game.order)), 4)
            positions.add(game.answer)

            def matches(order):
                for clue in game.clues:
                    left = order.index(clue[:2])
                    if '緊接' in clue:
                        if left != order.index(clue[5:7]) + 1:
                            return False
                    elif '早送出' in clue:
                        if left >= order.index(clue[3:5]):
                            return False
                    elif left == len(order) - 1 or ('第一' in clue and left == 0):
                        return False
                return True

            self.assertEqual([o for o in permutations(game.order) if matches(o)], [game.order])
            for i, choice in enumerate(game.choices):
                self.assertCountEqual(choice, game.order)
                self.assertEqual(i == game.answer, matches(choice))
                if i != game.answer:
                    self.assertIn(game.hints[i], game.clues)
                else:
                    self.assertEqual(game.hints[i], '')
        self.assertEqual(positions, {0, 1, 2})


class OrderUI(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = CheckinStore(Path(root.name) / 'game.sqlite3')
        self.cog = object.__new__(DailyCheckin)
        self.cog.store = self.store
        self.enterContext(patch.multiple(config, GUILD_ID=1, VERIFIED_ROLE_ID=20))
        self.enterContext(patch('cogs.menu.init_stats_db'))
        self.enterContext(patch('features.menu_actions.record_usage', new=AsyncMock()))
        self.enterContext(patch('features.menu_actions.add_member_hint', new=AsyncMock()))
        self.menu = Menu(MagicMock())
        self.menu.record_usage = AsyncMock()
        self.now = datetime(2026, 12, 31, 15, 59, 59, tzinfo=timezone.utc)
        clock = self.enterContext(patch('features.bar_order_store.datetime'))
        clock.now.side_effect = lambda tz: self.now.astimezone(tz)

    def click(self, code=None):
        inter = interaction()
        inter.user.roles = [NS(name='Verified', id=20, managed=False, permissions=discord.Permissions.none())]
        if code:
            inter.user.roles.append(NS(name=ROLE_NAMES[code], id=30, managed=False, permissions=discord.Permissions.none()))
        inter.user.pending = False
        inter.permissions.use_application_commands = True
        inter.message.flags = NS(ephemeral=True)
        inter.client.get_cog = {'DailyCheckin': self.cog, 'Menu': self.menu}.get
        return inter

    def entry(self):
        return next(b for b in SectionMenuView(self.menu, 'entertainment').children if b.item.id == 'bar_order')

    def rows(self):
        with connect_sqlite(self.store.path) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='bar_order_daily'").fetchone():
                return []
            return db.execute('SELECT * FROM bar_order_daily').fetchall()

    async def open(self):
        inter = self.click()
        await self.entry().callback(inter)
        inter.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        result = inter.edit_original_response.await_args.kwargs
        self.assertEqual(result['allowed_mentions'].to_dict()['parse'], [])
        self.assertIn('四杯挑戰', result['content'])
        self.assertNotIn('三杯', result['content'])
        self.assertFalse(any('三杯' in b.label for b in result['view'].children))
        return result['content'], result['view']

    async def press(self, button):
        inter = self.click()
        await button.callback(inter)
        inter.response.defer.assert_awaited_once()
        inter.followup.send.assert_not_called()
        result = inter.edit_original_response.await_args.kwargs
        self.assertEqual(result['allowed_mentions'].to_dict()['parse'], [])
        self.assertLess(len(result['content']), 550)
        return result['content'], result['view']

    def answer(self, view, right=True):
        index = (view.game.answer + (0 if right else 1)) % 3
        return next(b for b in view.children if b.label == 'ABC'[index])

    async def test_real_menu_game_loop_and_wording(self):
        for code in ('hk', 'tw', None):
            inter = self.click(code)
            await self.menu.open_main_menu(inter)
            home = inter.response.send_message.await_args.kwargs['view']
            inter = self.click(code)
            await next(b for b in home.children if b.item.id == 'entertainment').callback(inter)
            section = inter.response.send_message.await_args.kwargs
            entry = next(b for b in section['view'].children if b.item.id == 'bar_order')
            self.assertIn(entry.label, section['embed'].description)
            self.assertIn('Beta', entry.label)
            inter = self.click(code)
            inter.message.flags.ephemeral = False
            await entry.callback(inter)
            inter.response.edit_message.assert_not_called()
            inter.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            panel = inter.edit_original_response.await_args.kwargs
            self.assertIn('四杯挑戰', panel['content'])
            self.assertIn('5 俱樂部幣', section['embed'].description)
            self.assertIn('吧枱' if code == 'hk' else '吧台', panel['content'])
            first = panel['view']
            original = first.game
            wrong, retry = await self.press(self.answer(first, False))
            self.assertEqual(original, retry.game)
            self.assertIn('再試一次', wrong)
            success, done = await self.press(self.answer(retry))
            self.assertIn(original.reason, success)
            self.assertFalse(any(b.label in ('A', 'B', 'C') for b in done.children))
            self.assertEqual(len(done.children), 1)
            self.assertTrue(self.rows()[0][-1])
            self.now += timedelta(days=1)

    async def test_daily_retry_reopen_solved_and_lazy_reset(self):
        first, challenge = await self.open()
        original = challenge.game
        _, retry = await self.press(self.answer(challenge, False))
        self.cog.store = CheckinStore(self.store.path)
        reopened, other = await self.open()
        self.assertEqual(first, reopened)
        self.assertEqual(original, retry.game)
        done, solved = await self.press(self.answer(retry))
        self.assertIn('01/01 00:00', done)
        self.assertEqual(done, (await self.press(self.answer(other, False)))[0])
        self.assertEqual(done, (await self.open())[0])
        self.assertEqual(self.store.balance(1, 10), 0)
        self.now += timedelta(seconds=1)
        self.assertEqual(self.rows()[0][2], '2026-12-31')
        _, new = await self.open()
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0][2], '2027-01-01')
        self.assertFalse(new.daily.solved)

    async def test_midnight_old_answer_never_opens_new_day(self):
        _, old = await self.open()
        before = self.rows()
        self.now += timedelta(seconds=1)
        text, fresh = await self.press(self.answer(old))
        self.assertIn('跨日', text)
        self.assertIsNone(fresh.daily)
        self.assertEqual(before, self.rows())

    async def test_unauthorized_public_or_revoked_blocked(self):
        _, active = await self.open()
        before = self.rows()
        for key, value in [('id', 33), ('roles', []), ('pending', True), ('bot', True)]:
            inter = self.click()
            setattr(inter.user, key, value)
            await self.answer(active).callback(inter)
            self.assertTrue(inter.response.send_message.await_args.kwargs['ephemeral'])
            inter.edit_original_response.assert_not_called()
        inter = self.click()
        inter.message.flags.ephemeral = False
        await self.answer(active).callback(inter)
        inter.response.defer.assert_not_called()
        inter = self.click()
        inter.permissions.use_application_commands = False
        await self.entry().callback(inter)
        self.assertNotIn('view', inter.response.send_message.await_args.kwargs)
        self.assertEqual(before, self.rows())
        inter = self.click()
        inter.permissions.view_channel = False
        await self.answer(active).callback(inter)
        self.assertFalse(self.rows()[0][-1])

    async def test_revocation_during_acknowledgement(self):
        inter = self.click()

        async def revoke(**kwargs):
            inter.user.roles = []

        inter.response.defer.side_effect = revoke
        await self.entry().callback(inter)
        self.assertIn('會員資格', inter.edit_original_response.await_args.kwargs['content'])
        self.assertEqual(self.rows(), [])
        _, active = await self.open()
        inter = self.click()
        inter.response.defer.side_effect = revoke
        before = self.rows()
        await self.answer(active).callback(inter)
        self.assertTrue(inter.followup.send.await_args.kwargs['ephemeral'])
        self.assertEqual(self.rows(), before)

    async def test_double_click_lost_response_and_write_failure(self):
        with patch('features.bar_order_ui.open_daily', side_effect=sqlite3.OperationalError):
            failed = self.click()
            await self.entry().callback(failed)
            failed.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            self.assertIn('稍後再試', failed.edit_original_response.await_args.kwargs['content'])
            self.assertEqual(self.rows(), [])
        lost = self.click()
        lost.edit_original_response.side_effect = TimeoutError
        with self.assertLogs('con9sole-bartender.ui', level='ERROR'):
            await self.entry().callback(lost)
        self.assertTrue(lost.followup.send.await_args.kwargs['ephemeral'])
        before = self.rows()
        _, card = await self.open()
        self.assertEqual(before, self.rows())
        button = self.answer(card)
        clicks = [self.click(), self.click()]
        await asyncio.gather(*(button.callback(i) for i in clicks))
        self.assertEqual(sum(i.edit_original_response.await_count for i in clicks), 1)
        self.assertTrue(self.rows()[0][-1])
        self.assertEqual(len(before), 1)

    async def test_twenty_replays_keep_one_view_and_retire_old_answers(self):
        from discord.ui.view import ViewStore
        from core.card_navigation import MAIN_MENU_ID
        store = ViewStore(MagicMock())
        _, view = await self.open()
        self.addCleanup(view.stop)
        store.add_view(view, 500)
        old = self.answer(view)
        for _ in range(20):
            _, next_view = await self.press(self.answer(view, False))
            self.assertIs(next_view, view)
            store.add_view(next_view, 500)
            await asyncio.sleep(0)
            registered = store._views[500]
            self.assertEqual(len(registered), 4)
            self.assertIn((discord.ComponentType.button.value, MAIN_MENU_ID), registered)
            self.assertTrue(all(item.view is view for item in registered.values()))
        self.assertNotIn((discord.ComponentType.button.value, old.custom_id), registered)
        stale = self.click()
        await old.callback(stale)
        stale.edit_original_response.assert_not_called()
        _, finished = await self.press(self.answer(view))
        store.add_view(finished, 500)
        self.assertEqual(len(store._views[500]), 1)
        self.assertIn((discord.ComponentType.button.value, MAIN_MENU_ID), store._views[500])

    async def test_return_home_blocks_late_daily_but_failed_navigation_can_retry(self):
        from discord.ui.view import ViewStore
        from core.card_navigation import MAIN_MENU_ID
        store = ViewStore(MagicMock())
        _, view = await self.open()
        store.add_view(view, 500)
        challenge = self.answer(view)
        home = next(b for b in view.children if b.custom_id == MAIN_MENU_ID)
        failed = self.click()
        failed.client.get_cog = lambda _: None
        await home.callback(failed)
        self.assertFalse(view.is_finished())
        self.assertFalse(view.busy)
        nav = self.click()
        nav.type = discord.InteractionType.component
        nav.channel.permissions_for.return_value = nav.permissions

        async def replace_card(**kwargs):
            while_busy = self.click()
            await challenge.callback(while_busy)
            while_busy.edit_original_response.assert_not_called()
            store.remove_message_tracking(500)
            store.add_view(kwargs['view'], 500)
            nav.response.type = discord.InteractionResponseType.message_update

        nav.response.edit_message.side_effect = replace_card
        await home.callback(nav)
        self.assertTrue(view.is_finished())
        self.assertTrue(store._views[500])
        self.assertFalse(any(item.view is view for item in store._views[500].values()))
        late = self.click()
        await challenge.callback(late)
        late.edit_original_response.assert_not_called()
        self.assertFalse(self.rows()[0][-1])

    async def test_search_does_not_open_daily(self):
        search = MenuSearchModal(self.menu)
        search.query._value = '解謎'
        inter = self.click()
        await search.on_submit(inter)
        result = inter.response.send_message.await_args.kwargs
        self.assertTrue(result['ephemeral'])
        entry = next(b for b in result['view'].children if getattr(b, 'item', None)
                     and b.item.id == 'bar_order')
        self.assertEqual(self.rows(), [])
        from features.menu_search import find_paths
        self.assertFalse(find_paths('三杯', 'hk'))
        self.assertTrue(find_paths('四杯', 'hk'))
        await entry.callback(self.click())
        self.assertEqual(len(self.rows()), 1)
