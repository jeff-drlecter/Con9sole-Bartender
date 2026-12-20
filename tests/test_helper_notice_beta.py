"""Replay the staff message command and confirmation with synthetic REST and SQLite."""
import asyncio
from contextlib import asynccontextmanager
import json
import sqlite3
import threading
from types import SimpleNamespace as N
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import discord

from cogs.welcome_log import WelcomeLog
from core.sqlite_storage import connect_sqlite
from features import welcome_verification as verification
from features.helper_notice import HelperNotice
import test_staff_welcome_service as staff


class HelperNoticeTests(IsolatedAsyncioTestCase):
    patch = staff.StaffWelcomeTests.patch
    click = staff.StaffWelcomeTests.click
    verify = staff.StaffWelcomeTests.verify

    def setUp(self):
        staff.StaffWelcomeTests.setUp(self)
        self.message.channel = N(id=staff.WELCOME)
        self.roles[-1] = staff.role(staff.BOT_ROLE, 'Bot', 10, manage_roles=True, send_messages=True)
        self.command = WelcomeLog(self.bot).verify_newcomer
        # Run the unmodified service and TextChannel.send, mocking only I/O.
        self.state.allowed_mentions = discord.AllowedMentions.all()
        self.patch(self.state, 'create_message', lambda **_: N(id=1))
        self.sdk_send = self.state.http.send_message
        self.transport = self.patch(self.state.http, 'send_message', AsyncMock(return_value={}))

    def notice(self, uid=staff.NEW, actor=staff.STAFF, *, guild=staff.GUILD, channel=staff.WELCOME):
        destination = discord.TextChannel(state=self.state, guild=N(id=guild),
                                          data=dict(self.source_data, id=str(channel)))
        return HelperNotice(verification.STATS_DB, destination, actor, uid)

    def receipt(self, member):
        with connect_sqlite(verification.STATS_DB) as db:
            return db.execute('SELECT state FROM helper_verification_notice WHERE member_id=?',
                              (str(member),)).fetchall()

    async def replay_after_restart(self, uid, state):
        count = self.transport.await_count
        await self.notice(uid).send_once()
        self.assertEqual(self.transport.await_count, count)
        self.assertEqual(self.receipt(uid), [(state,)])

    async def open(self):
        i = self.click(staff.STAFF)
        await self.command.callback(i, self.message)
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        return i.edit_original_response.await_args.kwargs['view']

    async def confirm(self, view):
        i = self.click(staff.STAFF)
        i.response.send_message = AsyncMock()
        await view.confirm.callback(i)
        return i

    def check_private_success(self, i):
        self.assertIn(str(staff.VERIFIED), self.members[staff.NEW]['roles'])
        self.assertTrue(verification.remembered(staff.NEW))
        self.remove.assert_not_awaited()
        i.edit_original_response.assert_awaited_once()
        reply = i.edit_original_response.await_args.kwargs
        self.assertEqual(reply['content'], f'已為成員 `{staff.NEW}` 派發 Verified。')
        self.assertIsNone(reply['view'])
        self.assertEqual(reply['allowed_mentions'].to_dict(), {'parse': []})

    async def test_helper_success_public_copy_private_receipt_and_replay(self):
        old = self.message.content
        first, second = await self.open(), await self.open()
        self.transport.assert_not_awaited()
        result = await self.confirm(first)
        self.check_private_success(result)
        await self.confirm(first)
        await self.confirm(second)
        self.assertEqual(self.message.content, old)
        self.add.assert_awaited_once()
        self.transport.assert_awaited_once()
        self.assertEqual(self.transport.await_args.args, (staff.WELCOME,))
        payload = self.transport.await_args.kwargs['params'].payload
        self.assertEqual(payload['content'], f'協助員 <@{staff.STAFF}> 已協助 <@{staff.NEW}> 完成驗證。')
        self.assertTrue(payload['enforce_nonce'])
        self.assertEqual(payload['nonce'], f'c9hv:{staff.NEW}')
        self.assertEqual(payload['allowed_mentions'], {'parse': []})
        self.assertTrue(discord.MessageFlags._from_value(payload['flags']).suppress_notifications)
        self.assertNotIn('message_reference', payload)
        for key in ('embeds', 'attachments', 'components'):
            self.assertEqual(payload.get(key, []), [])
        await self.replay_after_restart(staff.NEW, 'sent')

    async def test_admin_only_and_dual_at_confirmation_are_admin(self):
        self.roles.append(staff.role(800, 'Management', 7, manage_guild=True))
        for uid, roles in [(staff.NEW, ['800']), (staff.OTHER, ['800', str(staff.HELPER)])]:
            self.message.content = f'🎉 歡迎 <@{uid}> 加入 **Guild**！'
            self.members[staff.STAFF]['roles'] = [str(staff.HELPER)]
            view = await self.open()
            self.members[staff.STAFF]['roles'] = roles
            await self.confirm(view)
            self.assertIn(str(staff.VERIFIED), self.members[uid]['roles'])
            self.assertIn(' admin ', self.add.await_args.kwargs['reason'])
        self.transport.assert_not_awaited()

    async def test_no_fallback_when_welcome_post_permission_is_lost(self):
        view = await self.open()
        self.source_data['permission_overwrites'] = [dict(
            id=str(staff.BOT), type=1, deny=str(discord.Permissions(send_messages=True).value), allow='0')]
        self.check_private_success(await self.confirm(view))
        self.transport.assert_not_awaited()

    async def test_only_configured_guild_and_original_text_channel(self):
        await self.notice(guild=staff.GUILD + 1).send_once()
        await self.notice(channel=staff.WELCOME + 1).send_once()
        with patch.dict(self.source_data, type=5):
            await self.notice().send_once()
        for other in (N(id=staff.WELCOME), None):
            await HelperNotice(verification.STATS_DB, other, staff.STAFF, staff.NEW).send_once()
        self.assertFalse(verification.STATS_DB.exists())
        self.transport.assert_not_awaited()

    async def test_replaced_source_after_preview_and_wrong_confirmation_channel(self):
        view = await self.open()
        self.message.content = f'🎉 歡迎 <@{staff.OTHER}> 加入 **Guild**！'
        await self.confirm(view)
        view = await self.open()
        i = self.click(staff.STAFF)
        i.channel_id += 1
        i.response.send_message = AsyncMock()
        await view.confirm.callback(i)
        i.response.send_message.assert_awaited_once()
        self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])
        self.add.assert_not_awaited()
        self.transport.assert_not_awaited()

    async def test_sdk_internal_server_error_retry_keeps_identical_enforced_nonce(self):
        # Run the pinned HTTPClient's retry loop against a fake session. The
        # first write may have reached Discord even though it returned 500.
        attempts = []
        view = await self.open()
        i = self.click(staff.STAFF)

        @asynccontextmanager
        async def request(method, url, *, data, **kwargs):
            attempts.append((method, url, json.loads(data), i.edit_original_response.await_count,
                             self.receipt(staff.NEW)))
            yield N(status=500 if len(attempts) == 1 else 200, headers={'content-type': 'application/json'},
                    text=AsyncMock(return_value='{}'))

        http = self.state.http
        ready = asyncio.Event()
        ready.set()
        self.patch(http, '_global_over', ready)
        self.patch(http, '_HTTPClient__session', N(request=request))
        self.patch(http, 'send_message', self.sdk_send)
        with patch('discord.http.asyncio.sleep', new_callable=AsyncMock):
            await view.confirm.callback(i)
        self.check_private_success(i)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])
        method, url, body, private_edits, receipt = attempts[0]
        self.assertEqual(method, 'POST')
        self.assertTrue(url.endswith(f'/channels/{staff.WELCOME}/messages'))
        self.assertTrue(body['enforce_nonce'])
        self.assertEqual(body['nonce'], f'c9hv:{staff.NEW}')
        self.assertEqual(private_edits, 1)
        self.assertEqual(receipt, [('pending',)])
        self.assertEqual(self.receipt(staff.NEW), [('sent',)])

    async def test_cancel_and_lost_helper_role(self):
        view = await self.open()
        i = self.click(staff.STAFF)
        i.response.edit_message = AsyncMock()
        await view.cancel.callback(i)
        await self.confirm(view)
        view = await self.open()
        self.members[staff.STAFF]['roles'] = [str(staff.GAME)]
        await self.confirm(view)
        self.add.assert_not_awaited()
        self.transport.assert_not_awaited()

    async def test_unknown_grant_never_announced(self):
        view = await self.open()
        self.add.side_effect = TimeoutError()
        with self.assertLogs('features.staff_welcome_ui', level='ERROR'):
            await self.confirm(view)
        self.assertIsNone(await self.open())
        self.transport.assert_not_awaited()

    async def test_private_confirmation_failure_does_not_fall_back_to_public(self):
        view = await self.open()
        i = self.click(staff.STAFF)
        i.edit_original_response.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await view.confirm.callback(i)
        self.add.assert_awaited_once()
        self.assertTrue(verification.remembered(staff.NEW))
        self.transport.assert_not_awaited()

    async def test_simultaneous_confirmations_have_one_grant_and_notice(self):
        first, second = await self.open(), await self.open()
        await asyncio.gather(self.confirm(first), self.confirm(second))
        self.add.assert_awaited_once()
        self.transport.assert_awaited_once()
        self.assertEqual(self.receipt(staff.NEW), [('sent',)])

    async def test_self_grant_has_no_notice(self):
        await self.verify()
        self.add.assert_awaited_once()
        self.transport.assert_not_awaited()

    async def test_notice_timeout_or_failure_keeps_verified_and_private_result(self):
        for uid, failure in [(staff.NEW, TimeoutError()), (staff.OTHER, discord.DiscordException())]:
            self.message.content = f'🎉 歡迎 <@{uid}> 加入 **Guild**！'
            self.transport.side_effect = failure
            with self.assertLogs('features.helper_notice', level='WARNING'):
                result = await self.confirm(await self.open())
            if uid == staff.NEW:
                self.check_private_success(result)
            self.assertIn(str(staff.VERIFIED), self.members[uid]['roles'])
            self.assertIn('已為成員', result.edit_original_response.await_args.kwargs['content'])
            await self.replay_after_restart(uid, 'needs_review')
            await self.notice(uid).send_once()
        self.assertEqual(self.transport.await_count, 2)
        self.remove.assert_not_awaited()

    async def test_separate_workers_race_for_same_newcomer(self):
        workers = [self.notice(actor=actor) for actor in (staff.STAFF, staff.OTHER)]
        barrier = threading.Barrier(2, timeout=5)

        def run(worker):
            barrier.wait()
            asyncio.run(worker.send_once())

        await asyncio.gather(*(asyncio.to_thread(run, worker) for worker in workers))
        self.transport.assert_awaited_once()
        self.assertEqual(self.receipt(staff.NEW), [('sent',)])

    async def test_lost_receipt_after_send_stays_pending(self):
        with patch.object(HelperNotice, '_finish', side_effect=sqlite3.OperationalError()), \
                self.assertLogs('features.helper_notice', level='WARNING'):
            self.check_private_success(await self.confirm(await self.open()))
        self.transport.assert_awaited_once()
        await self.replay_after_restart(staff.NEW, 'pending')

    async def test_storage_failure_before_reservation_keeps_private_success(self):
        with patch.object(HelperNotice, '_reserve', side_effect=sqlite3.OperationalError()), \
                self.assertLogs('features.helper_notice', level='WARNING'):
            self.check_private_success(await self.confirm(await self.open()))
        self.transport.assert_not_awaited()

    async def test_interrupted_before_send_never_reclaims_hold(self):
        self.assertTrue(self.notice()._reserve())
        await self.replay_after_restart(staff.NEW, 'pending')
        self.transport.assert_not_awaited()

    async def test_uncertain_identity_excluded_and_concurrent_receipt_once(self):
        for bad in (None, 'invalid', True, 0, 2**64):
            await self.notice(actor=bad).send_once()
            await self.notice(uid=bad).send_once()
        await self.notice(actor=staff.NEW).send_once()
        self.transport.assert_not_awaited()

        async def slow_delivery(*args, **kwargs):
            await asyncio.sleep(0)
            return {}

        self.transport.side_effect = slow_delivery
        await asyncio.gather(*(self.notice().send_once() for _ in range(3)))
        self.transport.assert_awaited_once()
