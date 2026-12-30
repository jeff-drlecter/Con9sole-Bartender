"""Actual join listener, eligibility, HTTP trace and SDK on an isolated loopback receiver."""
import asyncio
import json
from datetime import timedelta
from pathlib import Path
import socket
import sqlite3
import threading
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web
from multidict import CIMultiDict, CIMultiDictProxy
import discord

from bot import Bot
from cogs.welcome_log import WelcomeLog
from features import welcome_reminders as q, welcome_transport as transport
from tests import test_welcome_reminders as fixtures
from tests.test_welcome_reminder_card import BOT, NEW, ORIGINAL, REMINDER, WELCOME, VERIFIED

HEADERS = {'Via': 'fixture', 'Retry-After': '1', 'X-RateLimit-Global': 'true',
           'X-RateLimit-Scope': 'global'}


def reply(data, **options):
    return web.Response(body=json.dumps(data).encode(), content_type='application/json', **options)


class Recovery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.ReminderDeliveryTests.asyncSetUp(self)
        self.now = self.joiner.joined_at + q.DELAY
        self.enterContext(patch.object(q, '_utcnow', side_effect=lambda: self.now))
        self.calls = []
        self.created = []
        self.result = 'limit'
        self.pause = 0.02
        self.app = web.Application()
        self.app.router.add_post(f'/channels/{WELCOME}/messages', self.receive)
        self.probes = []

        async def probe(request):
            self.probes.append(self.http._global_over.is_set())
            return reply({'ok': True})

        self.app.router.add_get('/probe', probe)
        self.runner = web.AppRunner(self.app, access_log=None)
        await self.runner.setup()
        self.sock = self.enterContext(socket.socket())
        self.addAsyncCleanup(self.runner.cleanup)
        self.sock.bind(('127.0.0.1', 0))
        self.base = f'http://127.0.0.1:{self.sock.getsockname()[1]}'
        self.enterContext(patch.object(discord.http.Route, 'BASE', self.base))
        # No login. Use the actual Bot wiring and SDK transport, with the
        # upstream REST reads supplied by the existing member/card fixtures.
        with patch('bot.DATA_DIR', q.STATS_DB.parent):
            owner = Bot()
        self.addAsyncCleanup(owner.close)
        self.http.http_trace = owner.http.http_trace
        self.http._global_over = asyncio.Event()
        self.http._global_over.set()
        self.assertIsNone(self.http.token)
        self.http._HTTPClient__session = await self.enterAsyncContext(aiohttp.ClientSession(
            trace_configs=[self.http.http_trace], trust_env=False, timeout=aiohttp.ClientTimeout(total=4)))
        self.http.send_message = discord.http.HTTPClient.send_message.__get__(self.http)

    async def listen(self):
        if self.sock.fileno() == -1:
            await web.TCPSite(self.runner, '127.0.0.1', int(self.base.rsplit(':', 1)[1])).start()
        else:
            await web.SockSite(self.runner, self.sock).start()

    async def receive(self, request):
        data = await request.json()
        self.calls.append(data)
        if self.result in ('limit', 'partial'):
            return reply({'global': True, 'retry_after': self.pause},
                                     headers=HEADERS if self.result == 'limit' else {'Via': 'fixture'},
                                     status=429)
        if self.result == 'conflict':
            headers = CIMultiDict(HEADERS)
            headers.add('Retry-After', '301')
            return reply({'global': True, 'retry_after': self.pause}, headers=headers, status=429)
        if self.result == 'redirect':
            raise web.HTTPTemporaryRedirect(location=request.path)
        if self.result == 'error':
            return reply({}, status=502)
        self.created.append(data['nonce'])
        if self.result == 'drop':
            request.transport.abort()
            return web.Response()
        return reply(dict(self.cards[ORIGINAL], content=data['content'], id=str(REMINDER),
            nonce=data['nonce'], channel_id=str(WELCOME if self.result != 'wrong' else WELCOME+1),
            mentions=[self.members[NEW]['user']], mention_everyone=False, mention_roles=[]),
            headers={'X-RateLimit-Limit': '15', 'X-RateLimit-Remaining': '14',
                     'X-RateLimit-Reset-After': '2'})

    def state(self):
        with q.connect_sqlite(q.STATS_DB) as db:
            return db.execute('SELECT state FROM welcome_reminder WHERE member=?', (NEW,)).fetchone()[0]

    async def step(self):
        return await WelcomeLog(self.bot).reminders.process_next()

    async def test_global_restart_racing_workers_and_no_backfill(self):
        await self.listen()
        await self.step()
        self.assertEqual(self.state(), 'retry_wait')
        self.assertEqual(await self.step(), 1)
        self.assertEqual(len(self.calls), 1)
        self.result = 'ok'
        self.now += timedelta(seconds=1)
        await asyncio.gather(*(self.step() for _ in range(8)))
        self.assertEqual(self.state(), 'sent')
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[0], self.calls[1])
        self.assertEqual(self.calls[0]['allowed_mentions'], {'parse': [], 'users': [NEW]})
        self.assertTrue(self.calls[0]['enforce_nonce'])
        self.assertEqual(self.created, [f'c9wr:{ORIGINAL}'])
        self.assertIsNone(await self.step())

    async def test_refused_before_http(self):
        self.sock.close()
        await self.step()
        self.assertEqual(self.state(), 'retry_wait')
        self.assertEqual(await self.step(), 5)
        self.assertEqual(self.calls, [])
        await self.listen()
        self.now += timedelta(seconds=5)
        self.result = 'ok'
        await self.step()
        self.assertEqual((self.state(), len(self.calls)), ('sent', 1))

    async def test_second_refusal_never_rearms(self):
        self.sock.close()
        await self.step()
        self.now += timedelta(seconds=5)
        await self.step()
        self.assertEqual(self.state(), 'needs_review')
        self.now += timedelta(seconds=10)
        self.assertIsNone(await self.step())
        self.assertEqual(self.calls, [])

    async def test_late_first_refusal_cannot_schedule_replay(self):
        self.now += timedelta(minutes=5)
        await self.listen()
        await self.step()
        self.assertEqual(self.state(), 'needs_review')
        self.assertIsNone(await self.step())
        self.assertEqual(len(self.calls), 1)

    async def test_process_exit_after_journal_then_recover(self):
        # A separate interpreter reopens only this fixture's DB and uses
        # the same synthetic join timestamp and original-card snowflake.
        scratch = self.enterContext(tempfile.TemporaryDirectory(prefix='c932-reminder-'))
        child = await asyncio.create_subprocess_exec(
            sys.executable, '-B', '-m', 'tests.welcome_crash', self.joiner.joined_at.isoformat(),
            cwd=Path(__file__).resolve().parents[1],
            env={'DRINK_DATA_DIR': scratch, 'TMPDIR': scratch})
        try:
            self.assertEqual(await asyncio.wait_for(child.wait(), 15), 86)
        finally:
            if child.returncode is None:
                child.kill()
                await child.wait()
        from features import welcome_verification
        snapshot = Path(scratch) / 'crash.sqlite3'
        self.enterContext(patch.object(q, 'STATS_DB', snapshot))
        self.enterContext(patch.object(welcome_verification, 'STATS_DB', snapshot))
        self.assertEqual(self.state(), 'retry_wait')
        with q.connect_sqlite(q.STATS_DB) as db:
            # Old workers read waiting rows only, so a rollback won't replay.
            self.assertEqual(db.execute("SELECT count(*) FROM welcome_reminder WHERE state='waiting'").fetchone()[0], 0)
        await self.listen()
        self.result = 'ok'
        self.assertEqual(await self.step(), 1)
        self.now += timedelta(seconds=1)
        await self.step()
        self.assertEqual(self.state(), 'sent')
        self.assertEqual(self.created, [f'c9wr:{ORIGINAL}'])
        self.assertIsNone(await self.step())

    async def test_pause_also_covers_another_due_row(self):
        await self.listen()
        await self.step()
        q._schedule(q.Welcome(self.joiner.guild.id, NEW+1, q._key(self.joiner.joined_at), ORIGINAL+1))
        self.assertEqual(await self.step(), 1)
        self.assertEqual(len(self.calls), 1)

    async def test_reserved_and_unconfirmed_rows_never_rearmed(self):
        await self.listen()
        for state in ('reserved', 'needs_review', 'retry_reserved', 'retry_checking', 'sent'):
            with q.connect_sqlite(q.STATS_DB) as db:
                db.execute('UPDATE welcome_reminder SET state=?', (state,))
            self.assertIsNone(await self.step())
        self.assertEqual(self.calls, [])

    async def test_locked_journal_cannot_prevent_sdk_pause(self):
        await self.listen()
        gate = self.http._global_over
        paused = asyncio.Event()
        self.enterContext(patch.object(gate, 'clear', side_effect=lambda: (paused.set(), asyncio.Event.clear(gate))))
        with patch.object(q.welcome_retry, 'defer', side_effect=sqlite3.OperationalError('busy')):
            await self.step()
        self.assertTrue(paused.is_set())
        self.assertTrue(gate.is_set())
        self.assertEqual(self.state(), 'needs_review')
        self.assertIsNone(await self.step())
        self.assertEqual(len(self.calls), 1)

    async def test_worker_unload_mid_global_wait_releases_other_route(self):
        await self.listen()
        self.pause = 0.2
        gate = self.http._global_over
        paused = asyncio.Event()

        def clear():
            asyncio.Event.clear(gate)
            paused.set()

        # Use the same SDK and gate with a distinct, read-only loopback route.
        worker = self.welcome.reminders
        self.bot.wait_until_ready = AsyncMock()
        with patch.object(gate, 'clear', side_effect=clear):
            worker.start()
            self.addAsyncCleanup(worker.stop)
            await asyncio.wait_for(paused.wait(), 2)
            self.assertFalse(gate.is_set())
            other = asyncio.create_task(self.http.request(discord.http.Route('GET', '/probe')))
            await asyncio.wait_for(worker.stop(), 2)
            self.assertEqual(await asyncio.wait_for(other, 2), {'ok': True})
        self.assertTrue(gate.is_set())
        self.assertEqual(self.probes, [True])
        self.assertEqual(self.state(), 'retry_wait')
        self.assertEqual(len(self.calls), 1)

    async def test_slow_journal_does_not_delay_sdk_and_is_drained_on_cancel(self):
        await self.listen()
        loop = asyncio.get_running_loop()
        started, paused = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        gate = self.http._global_over
        original = q.welcome_retry.defer

        def delayed(*args):
            loop.call_soon_threadsafe(started.set)
            if not release.wait(5):
                raise RuntimeError('journal never released')
            original(*args)

        def clear():
            asyncio.Event.clear(gate)
            paused.set()

        with patch.object(gate, 'clear', side_effect=clear), patch.object(q.welcome_retry, 'defer', delayed):
            task = asyncio.create_task(self.step())
            try:
                await asyncio.wait_for(started.wait(), 2)
                await asyncio.wait_for(paused.wait(), 2)
                await asyncio.wait_for(gate.wait(), 2)
                self.assertFalse(task.done())
                task.cancel()
                await asyncio.sleep(0)
            finally:
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertEqual(self.state(), 'retry_wait')
        self.assertEqual(len(self.calls), 1)

    async def test_second_rejection_terminal(self):
        await self.listen()
        await self.step()
        self.now += timedelta(seconds=1)
        await self.step()
        self.now += timedelta(seconds=10)
        self.assertIsNone(await self.step())
        self.assertEqual((self.state(), len(self.calls)), ('needs_review', 2))

    async def test_verified_before_retry(self):
        await self.listen()
        await self.step()
        self.members[NEW]['roles'].append(str(VERIFIED))
        self.now += timedelta(seconds=1)
        await self.step()
        self.assertEqual((self.state(), len(self.calls)), ('skipped', 1))

    async def test_missing_card_before_retry(self):
        await self.listen()
        await self.step()
        del self.cards[ORIGINAL]
        self.now += timedelta(seconds=1)
        await self.step()
        self.assertEqual((self.state(), len(self.calls)), ('skipped', 1))

    async def test_expired_retry_no_call(self):
        await self.listen()
        await self.step()
        self.now += timedelta(minutes=5)
        await self.step()
        self.assertEqual((self.state(), len(self.calls)), ('skipped', 1))

    async def hold(self, result):
        await self.listen()
        self.result = result
        await self.step()
        self.assertEqual(self.state(), 'needs_review')
        self.now += timedelta(seconds=60)
        self.assertIsNone(await self.step())
        self.assertEqual(len(self.calls), 1)

    async def test_response_lost_after_creation(self):
        await self.hold('drop')
        self.assertEqual(len(self.created), 1)

    async def test_wrong_receipt(self):
        await self.hold('wrong')
        self.assertTrue(any(bucket.limit == 15 for bucket in self.http._buckets.values()))

    async def test_redirect(self):
        await self.hold('redirect')

    async def test_sdk_replay_blocked(self):
        await self.hold('error')

    async def test_incomplete_limit(self):
        await self.hold('partial')

    async def test_contradictory_global_delay_never_rearms(self):
        await self.hold('conflict')
        self.assertTrue(self.http._global_over.is_set())

    def test_reject_duplicate_or_ambiguous_global_headers(self):
        body = {'global': True, 'retry_after': 1}
        for key, value in [('retry-after', '301'), ('Retry-After', '1'),
                           ('X-RateLimit-Global', 'false'), ('x-ratelimit-scope', 'user')]:
            with self.subTest(key=key, value=value):
                headers = CIMultiDict(HEADERS)
                headers.add(key, value)
                self.assertIsNone(transport.global_delay(CIMultiDictProxy(headers), body))
        for value in ('1, 301', '1_0', '+1', '1e1', '1.', 'NaN', '0'):
            self.assertIsNone(transport.global_delay({**HEADERS, 'Retry-After': value}, body))
        self.assertEqual(transport.global_delay({**HEADERS, 'Retry-After': '1.75'}, body), 1.75)

    def test_invalid_delay(self):
        for delay in (-1, 0, True, '10', float('nan'), float('inf')):
            self.assertIsNone(transport.global_delay(HEADERS, {'global': True, 'retry_after': delay}))
        self.assertEqual(transport.global_delay(HEADERS, {'global': True, 'retry_after': 1.5}), 1.5)
