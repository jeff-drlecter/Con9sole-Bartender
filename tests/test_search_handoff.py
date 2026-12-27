"""Read-only worker lifecycle, failback and permission boundaries."""
import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from features.menu_search import _matches, MenuSearchModal
from features.search_handoff import LANGUAGES, TERMS, SearchHandoff
from quick_bar_fakes import interaction
import test_channel_locator as locator


class SearchHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.route = SearchHandoff()
        self.addAsyncCleanup(self.route.close)

    async def test_no_eager_child_all_locales_and_no_arbitrary_text(self):
        self.assertIsNone(self.route._worker)
        self.assertTrue(await self.route.prepare())
        child = self.route._worker
        for locale in LANGUAGES:
            for term in TERMS:
                self.assertEqual(await self.route.lookup(term, locale), _matches(term, locale))
        self.assertIs(self.route._worker, child)
        with patch.object(self.route, '_read', side_effect=AssertionError('unexpected IPC')):
            for query in ('unknown user text', '<@1234> @everyone', 'IG ', '管理工具', 'x' * 81):
                self.assertEqual(await self.route.lookup(query, 'hk'), _matches(query, 'hk'))
        self.assertFalse(await self.route.prepare())
        await self.route.close()
        self.assertIsNotNone(child.returncode)
        self.assertFalse(await self.route.prepare())

    async def test_malformed_admission_never_replaces_owner(self):
        read = self.route._read
        async def obsolete(*args):
            serial, line = await read(*args)
            return serial, line.replace(b'indexed-v1', b'old-version')
        with patch.object(self.route, '_read', obsolete):
            self.assertFalse(await self.route.prepare())
        self.assertIsNone(self.route._worker)
        self.assertEqual(await self.route.lookup('約局', 'hk'), _matches('約局', 'hk'))
        with patch.object(self.route, '_spawn', side_effect=OSError):
            self.assertFalse(await self.route.prepare())
        self.assertTrue(await self.route.prepare())

    async def test_two_admissions_one_worker_wrong_serial_falls_back(self):
        results = await asyncio.gather(self.route.prepare(), self.route.prepare())
        self.assertEqual(sorted(results), [False, True])
        child = self.route._worker
        read = self.route._read
        async def wrong(*args):
            serial, line = await read(*args)
            return serial+1, line
        with patch.object(self.route, '_read', wrong):
            self.assertEqual(await self.route.lookup('簽到', 'hk'), _matches('簽到', 'hk'))
        self.assertIsNone(self.route._worker)
        self.assertIsNotNone(child.returncode)

    async def test_cancellation_discards_pipe_and_unread_reply(self):
        self.assertTrue(await self.route.prepare())
        child = self.route._worker
        started = asyncio.Event()
        async def withhold(*args):
            child.stdin.write(b'[888,0,0]\n')
            await child.stdin.drain()
            started.set()
            await asyncio.Event().wait()
        with patch.object(self.route, '_read', withhold):
            task = asyncio.create_task(self.route.lookup('公會', 'tw'))
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertIsNotNone(child.returncode)
        self.assertTrue(await self.route.prepare())
        self.assertEqual(await self.route.lookup('公會', 'tw'), _matches('公會', 'tw'))

    async def test_channel_access_rechecked_after_worker_reply(self):
        case = locator.LocatorTests()
        case.setUp()
        self.assertIn(str(locator.CHAT), case.links())
        self.assertTrue(await self.route.prepare())
        read = self.route._read
        async def revoke(*args):
            result = await read(*args)
            case.add(locator.CHAT, case.chat.name, overwrites=[
                dict(id=str(locator.GID), type=0, deny=str(locator.VIEW), allow='0')])
            return result
        modal = MenuSearchModal(SimpleNamespace(), ranker=self.route)
        modal.query._value = 'FC27 吹水'
        event = interaction(user=case.user, guild=case.guild, channel=case.chat)
        with patch.object(self.route, '_read', revoke):
            await modal.on_submit(event)
        self.assertEqual(case.links(), '')
        event.response.send_message.assert_awaited_once()
        call = event.response.send_message.await_args
        self.assertIn('找不到', call.args[0])
        self.assertNotIn(str(locator.CHAT), call.args[0])
        self.assertTrue(call.kwargs['ephemeral'])
        self.assertFalse(call.kwargs['allowed_mentions'].to_dict()['parse'])

    async def test_uncertain_reply_does_not_replay_submit(self):
        self.assertTrue(await self.route.prepare())
        for error in (TimeoutError(), json.JSONDecodeError('truncated', '{', 1), KeyError('interaction')):
            with self.subTest(error=type(error).__name__):
                start = self.route._serial
                modal = MenuSearchModal(SimpleNamespace(), ranker=self.route)
                event = interaction()
                event.response.send_message = AsyncMock(side_effect=error)
                event.response.is_done.return_value = isinstance(error, KeyError)
                components = [dict(type=4, custom_id=modal.query.custom_id, value='公會')]
                with self.assertLogs("features.menu_search", level="WARNING") as logs:
                    await modal._scheduled_task(event, components, {})
                self.assertIn(type(error).__name__, logs.output[0])
                self.assertNotIn('公會', logs.output[0])
                event.response.send_message.assert_awaited_once()
                event.followup.send.assert_not_called()
                self.assertEqual(self.route._serial, start+1)
                self.assertTrue(modal.is_finished())

    async def test_default_keeps_existing_error_handler(self):
        modal = MenuSearchModal(SimpleNamespace())
        modal.query._value = '公會'
        event = interaction()
        event.response.send_message = AsyncMock(side_effect=TimeoutError)
        with self.assertRaises(TimeoutError):
            await modal.on_submit(event)
        event.response.send_message.assert_awaited_once()
