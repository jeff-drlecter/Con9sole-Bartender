"""Replay the staff message command and confirmation with synthetic REST and SQLite."""
import asyncio
import sqlite3
import threading
from types import SimpleNamespace as N
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import discord

from cogs.welcome_log import WelcomeLog
from core.sqlite_storage import connect_sqlite
from features import welcome_verification as verification
from features.role_audit_reason import encode_role_audit_reason
from helper_notice_beta import HelperNoticeBeta
import test_staff_welcome_service as staff


class HelperNoticeTests(IsolatedAsyncioTestCase):
    patch = staff.StaffWelcomeTests.patch
    click = staff.StaffWelcomeTests.click
    verify = staff.StaffWelcomeTests.verify

    def setUp(self):
        staff.StaffWelcomeTests.setUp(self)
        self.message.channel = N(id=staff.WELCOME)
        self.preview = HelperNoticeBeta(verification.STATS_DB)
        self.command = WelcomeLog(self.bot).verify_newcomer
        original = self.service.staff_grant
        self.completed = {}
        grant_role = self.add.side_effect

        def synthetic_role_write(guild, uid, rid, *, reason):
            grant_role(guild, uid, rid, reason=reason)
            if guild == staff.GUILD and rid == staff.VERIFIED:
                self.completed[uid] = reason

        self.add.side_effect = synthetic_role_write

        async def replay(interaction, source, target):
            # Only after the actual service returns success. Match the exact
            # target of the fake SDK write, never scrape the private result.
            member = await original(interaction, source, target)
            if member.id == target:
                await self.preview.after_success(actor=interaction.user.id, member=member.id,
                                                 reason=self.completed.get(member.id))
            return member

        self.patch(self.service, 'staff_grant', replay)

    def receipt(self, member):
        with connect_sqlite(verification.STATS_DB) as db:
            return db.execute('SELECT state FROM helper_notice_beta WHERE member=?',
                              (str(member),)).fetchall()

    async def replay_after_restart(self, uid, state):
        restarted = HelperNoticeBeta(verification.STATS_DB)
        await restarted.after_success(actor=staff.STAFF, member=uid, reason=self.completed[uid])
        restarted.transport.assert_not_awaited()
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
        self.preview.transport.assert_not_awaited()
        result = await self.confirm(first)
        self.check_private_success(result)
        await self.confirm(first)
        await self.confirm(second)
        self.assertEqual(self.message.content, old)
        self.add.assert_awaited_once()
        self.preview.transport.assert_awaited_once()
        payload = self.preview.transport.await_args.kwargs['params'].payload
        self.assertEqual(payload['content'], f'協助員 <@{staff.STAFF}> 已協助 <@{staff.NEW}> 完成驗證。 (Beta)')
        self.assertEqual(payload['allowed_mentions'], {'parse': []})
        self.assertTrue(discord.MessageFlags._from_value(payload['flags']).suppress_notifications)
        self.assertNotIn('message_reference', payload)
        for key in ('embeds', 'attachments', 'components'):
            self.assertEqual(payload.get(key, []), [])
        await self.replay_after_restart(staff.NEW, 'simulated')

    async def test_admin_only_and_dual_at_confirmation_are_admin(self):
        self.roles.append(staff.role(800, 'Management', 7, manage_guild=True))
        for uid, roles in [(staff.NEW, ['800']), (staff.OTHER, ['800', str(staff.HELPER)])]:
            self.message.content = f'🎉 歡迎 <@{uid}> 加入 **Guild**！'
            self.members[staff.STAFF]['roles'] = [str(staff.HELPER)]
            view = await self.open()
            self.members[staff.STAFF]['roles'] = roles
            await self.confirm(view)
            self.assertIn(str(staff.VERIFIED), self.members[uid]['roles'])
            self.assertIn(' admin ', self.completed[uid])
        self.preview.transport.assert_not_awaited()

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
        self.preview.transport.assert_not_awaited()

    async def test_unknown_grant_never_announced(self):
        view = await self.open()
        self.add.side_effect = TimeoutError()
        with self.assertLogs('features.staff_welcome_ui', level='ERROR'):
            await self.confirm(view)
        self.assertIsNone(await self.open())
        self.preview.transport.assert_not_awaited()

    async def test_self_grant_has_no_notice(self):
        await self.verify()
        self.add.assert_awaited_once()
        self.preview.transport.assert_not_awaited()

    async def test_notice_timeout_or_failure_keeps_verified_and_private_result(self):
        for uid, failure in [(staff.NEW, TimeoutError()), (staff.OTHER, discord.DiscordException())]:
            self.message.content = f'🎉 歡迎 <@{uid}> 加入 **Guild**！'
            self.preview.transport.side_effect = failure
            result = await self.confirm(await self.open())
            if uid == staff.NEW:
                self.check_private_success(result)
            self.assertIn(str(staff.VERIFIED), self.members[uid]['roles'])
            self.assertIn('已為成員', result.edit_original_response.await_args.kwargs['content'])
            await self.replay_after_restart(uid, 'needs_review')
            await self.preview.after_success(actor=staff.STAFF, member=uid, reason=self.completed[uid])
        self.assertEqual(self.preview.transport.await_count, 2)
        self.remove.assert_not_awaited()

    async def test_separate_workers_race_for_same_newcomer(self):
        workers = [HelperNoticeBeta(verification.STATS_DB) for _ in range(2)]
        barrier = threading.Barrier(2, timeout=5)

        def run(worker, actor):
            reason = encode_role_audit_reason(actor, 'helper', 'verification_grant')
            barrier.wait()
            asyncio.run(worker.after_success(actor=actor, member=staff.NEW, reason=reason))

        await asyncio.gather(*(asyncio.to_thread(run, worker, actor)
                               for worker, actor in zip(workers, (staff.STAFF, staff.OTHER))))
        self.assertEqual(sum(w.transport.await_count for w in workers), 1)
        self.assertEqual(self.receipt(staff.NEW), [('simulated',)])

    async def test_lost_receipt_after_send_stays_pending(self):
        with patch.object(self.preview, 'finish', side_effect=sqlite3.OperationalError()):
            self.check_private_success(await self.confirm(await self.open()))
        self.preview.transport.assert_awaited_once()
        await self.replay_after_restart(staff.NEW, 'pending')

    async def test_storage_failure_before_reservation_keeps_private_success(self):
        with patch.object(self.preview, 'reserve', side_effect=sqlite3.OperationalError()):
            self.check_private_success(await self.confirm(await self.open()))
        self.preview.transport.assert_not_awaited()

    async def test_interrupted_before_send_never_reclaims_hold(self):
        self.assertTrue(self.preview.reserve(staff.NEW))
        self.completed[staff.NEW] = encode_role_audit_reason(staff.STAFF, 'helper', 'verification_grant')
        await self.replay_after_restart(staff.NEW, 'pending')

    async def test_uncertain_identity_excluded_and_concurrent_receipt_once(self):
        reason = encode_role_audit_reason(staff.STAFF, 'helper', 'verification_grant')
        for bad in (None, 'invalid', reason.replace('helper', 'self'),
                    reason.replace('verification_grant', 'role_grant')):
            await self.preview.after_success(actor=staff.STAFF, member=staff.NEW, reason=bad)
        await self.preview.after_success(actor=staff.OTHER, member=staff.NEW, reason=reason)
        self.preview.transport.assert_not_awaited()
        async def slow_delivery(*args, **kwargs):
            await asyncio.sleep(0)
            return {}

        self.preview.transport.side_effect = slow_delivery
        await asyncio.gather(*(self.preview.after_success(actor=staff.STAFF, member=staff.NEW, reason=reason)
                               for _ in range(3)))
        self.preview.transport.assert_awaited_once()
