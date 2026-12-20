"""Staff preview/confirmation uses fresh REST state and the self-verification ledger."""
import asyncio
from datetime import timedelta
import sqlite3
import unittest
from unittest.mock import patch

import discord

from features import welcome_verification as v
from cogs.welcome_log import WelcomeLog
from features.role_audit_reason import RoleAuditReason, parse_role_audit_reason
import test_welcome_verification as base
from test_welcome_verification import (
    BOT, BOT_ROLE, GAME, GUILD, HELPER, HIGH, JOINED, NEW, OTHER,
    STAFF, VERIFIED, WELCOME, role,
)


class StaffWelcomeTests(unittest.IsolatedAsyncioTestCase):
    patch = base.VerifyTests.patch
    click = base.VerifyTests.click
    verify = base.VerifyTests.verify
    revoke = base.VerifyTests.revoke

    def setUp(self):
        base.VerifyTests.setUp(self)
        self.message.created_at = JOINED + timedelta(seconds=1)
        self.message.content = f'🎉 歡迎 <@{NEW}> 加入 **Guild**！'
        self.service = self.cog.verification

    async def preview(self):
        return await self.service.staff_candidate(self.click(STAFF), self.message.id)

    async def confirm(self, target_id=NEW):
        return await self.service.staff_grant(self.click(STAFF), self.message.id, target_id)

    async def denied(self, call):
        with self.assertRaises(v.CheckFailed):
            await call()
        self.add.assert_not_awaited()

    async def test_readonly_preview_confirm_audit_and_replay(self):
        self.assertEqual((await self.preview()).id, NEW)
        self.assertFalse(v.STATS_DB.exists())
        self.add.assert_not_awaited()
        grant = await self.confirm()
        self.assertEqual(grant.target.id, NEW)
        self.assertIsNone(grant.notice)  # This bot has no permission to send.
        self.assertTrue(v.remembered(NEW))
        self.assertEqual(self.add.await_args.args, (GUILD, NEW, VERIFIED))
        self.assertEqual(parse_role_audit_reason(self.add.await_args.kwargs['reason']),
                         RoleAuditReason(STAFF, 'helper', 'verification_grant'))
        with self.assertRaises(v.CheckFailed):
            await self.confirm()
        self.add.assert_awaited_once()
        self.remove.assert_not_awaited()

    async def test_real_message_command_private_preview_and_confirm(self):
        self.message.channel = base.N(id=WELCOME)
        i = self.click(STAFF)
        command = WelcomeLog(self.bot).verify_newcomer
        await command.callback(i, self.message)
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        preview = i.edit_original_response.await_args.kwargs
        self.assertEqual(preview['allowed_mentions'].to_dict(), discord.AllowedMentions.none().to_dict())
        self.assertIn(str(NEW), preview['content'])
        self.assertFalse(v.STATS_DB.exists())
        confirmation = self.click(STAFF)
        confirmation.message = base.N(id=2468)  # Private prompt has its own message ID.
        await preview['view'].confirm.callback(confirmation)
        self.assertEqual(self.add.await_args.args, (GUILD, NEW, VERIFIED))
        self.assertEqual(parse_role_audit_reason(self.add.await_args.kwargs['reason']),
                         RoleAuditReason(STAFF, 'helper', 'verification_grant'))
        final = confirmation.edit_original_response.await_args.kwargs
        self.assertIsNone(final['view'])
        self.assertEqual(final['allowed_mentions'].to_dict(), discord.AllowedMentions.none().to_dict())
        self.assertIn('已為成員', final['content'])

    async def test_message_command_changed_permission_confirmation_fails_closed(self):
        self.message.channel = base.N(id=WELCOME)
        i = self.click(STAFF)
        await WelcomeLog(self.bot).verify_newcomer.callback(i, self.message)
        view = i.edit_original_response.await_args.kwargs['view']
        self.members[STAFF]['roles'] = [str(GAME)]
        confirmation = self.click(STAFF)
        await view.confirm.callback(confirmation)
        self.assertIsNone(confirmation.edit_original_response.await_args.kwargs['view'])
        self.assertFalse(v.STATS_DB.exists())
        self.add.assert_not_awaited()

    async def test_preview_existing_database_does_not_create_table(self):
        with sqlite3.connect(v.STATS_DB) as db:
            db.execute('CREATE TABLE unrelated(value INTEGER)')
        before = v.STATS_DB.read_bytes()
        await self.preview()
        self.assertEqual(v.STATS_DB.read_bytes(), before)
        with sqlite3.connect(v.STATS_DB) as db:
            self.assertEqual(db.execute('SELECT name FROM sqlite_master').fetchall(), [('unrelated',)])

    async def test_confirm_refreshes_source_and_target_not_interaction_copy(self):
        target = await self.preview()
        self.message.content = f'🎉 歡迎 <@{OTHER}> 加入 **Guild**！'
        await self.denied(lambda: self.confirm(target.id))
        self.assertFalse(v.STATS_DB.exists())
        self.message.content = f'🎉 歡迎 <@{NEW}> 加入 **Guild**！'
        self.members[NEW]['joined_at'] = (JOINED + timedelta(minutes=2)).isoformat()
        await self.denied(self.confirm)

    async def test_prior_membership_and_missing_join_never_eligible(self):
        self.message.created_at = JOINED - timedelta(seconds=1)
        await self.denied(self.preview)
        self.message.created_at = JOINED + timedelta(seconds=1)
        self.members[NEW].pop('joined_at')
        await self.denied(self.preview)

    async def test_author_signature_button_exact_id_and_channel(self):
        for attr, value in [('id', 999), ('webhook_id', BOT), ('content', f'🎉 歡迎 <@!{NEW}> 加入 **Guild**！'),
                            ('content', f'quoted: 🎉 歡迎 <@{NEW}> 加入 **Guild**！'), ('components', [])]:
            with self.subTest(attr=attr), patch.object(self.message, attr, value):
                await self.denied(lambda: self.service.staff_candidate(self.click(STAFF), 1234))
        with patch.object(self.message.author, 'id', STAFF):
            await self.denied(self.preview)
        with patch.object(self.old_button, 'disabled', True):
            await self.denied(self.preview)
        i = self.click(STAFF)
        i.channel_id = WELCOME + 1
        await self.denied(lambda: self.service.staff_candidate(i, self.message.id))

    async def test_fresh_actor_authority_only_role_ids_not_names_or_manage_roles(self):
        await self.preview()
        self.members[STAFF]['roles'] = [str(GAME)]
        self.roles[3]['name'] = 'Helpers'
        await self.denied(self.confirm)
        self.roles[3]['permissions'] = str(discord.Permissions(manage_roles=True).value)
        await self.denied(self.confirm)
        self.assertFalse(v.STATS_DB.exists())

    async def test_admin_and_manage_guild_policy(self):
        for permission in ('administrator', 'manage_guild'):
            with self.subTest(permission=permission):
                self.roles.append(role(800, 'Management', 7, **{permission: True}))
                self.members[STAFF]['roles'] = ['800']
                target = NEW if permission == 'administrator' else OTHER
                self.message.content = f'🎉 歡迎 <@{target}> 加入 **Guild**！'
                await self.confirm(target)
                self.assertEqual(parse_role_audit_reason(self.add.await_args.kwargs['reason']),
                                 RoleAuditReason(STAFF, 'admin', 'verification_grant'))
                self.roles.pop()

    async def test_hidden_source_and_actor_timeout_on_confirm(self):
        await self.preview()
        self.source_data['permission_overwrites'] = [dict(
            id=str(STAFF), type=1, deny=str(discord.Permissions(view_channel=True).value), allow='0')]
        await self.denied(self.confirm)
        self.source_data['permission_overwrites'] = []
        self.members[STAFF]['communication_disabled_until'] = (JOINED + timedelta(days=1)).isoformat()
        await self.denied(self.confirm)

    async def test_screening_protected_target_and_hierarchy(self):
        for field, value in [('pending', True), ('pending', None), ('flags', 4), ('flags', None),
                             ('roles', [str(HELPER)]), ('roles', [str(HIGH)]), ('roles', [str(BOT_ROLE)]),
                             ('roles', ['999']),
                             ('communication_disabled_until', (JOINED + timedelta(days=1)).isoformat())]:
            with self.subTest(field=field, value=value), patch.dict(self.members[NEW], {field: value}):
                await self.denied(self.preview)
        with patch.dict(self.members[NEW]['user'], bot=True):
            await self.denied(self.preview)
        with patch.dict(self.guild_data, owner_id=str(NEW)):
            await self.denied(self.preview)
        self.message.content = f'🎉 歡迎 <@{STAFF}> 加入 **Guild**！'
        await self.denied(self.preview)

    async def test_role_and_bot_permission_drift(self):
        await self.preview()
        for field, value in [('managed', True), ('permissions', str(1 << 60)), ('position', 11)]:
            with self.subTest(field=field), patch.dict(self.roles[1], {field: value}):
                await self.denied(self.confirm)
        with patch.dict(self.roles[-1], permissions='0'):
            await self.denied(self.confirm)
        self.source_data['permission_overwrites'] = [dict(
            id=str(VERIFIED), type=0, deny='0', allow=str(discord.Permissions(manage_messages=True).value))]
        await self.denied(self.confirm)

    async def test_already_verified_preview_never_writes_ledger(self):
        self.members[NEW]['roles'].append(str(VERIFIED))
        await self.denied(self.preview)
        self.assertFalse(v.STATS_DB.exists())

    async def test_revoke_between_preview_confirm_and_restart_preserves_hold(self):
        await self.preview()
        await self.revoke()
        with self.assertRaisesRegex(v.CheckFailed, '管理員覆核'):
            await self.confirm()
        self.service = v.WelcomeVerification()
        await self.denied(self.preview)
        self.assertEqual(await self.verify(), v.REVIEW)

    async def test_concurrent_self_and_staff_confirm_once(self):
        await self.preview()
        outcomes = await asyncio.gather(self.verify(), self.confirm(), return_exceptions=True)
        self.assertFalse(any(isinstance(result, Exception) and not isinstance(result, v.CheckFailed)
                             for result in outcomes))
        self.add.assert_awaited_once()
        self.assertEqual(self.members[NEW]['roles'].count(str(VERIFIED)), 1)

    async def test_concurrent_staff_first_then_self_uses_same_lock(self):
        outcomes = await asyncio.gather(self.confirm(), self.verify(), return_exceptions=True)
        self.assertFalse(any(isinstance(result, Exception) for result in outcomes))
        self.add.assert_awaited_once()
        self.assertEqual(self.members[NEW]['roles'].count(str(VERIFIED)), 1)

    async def test_lost_response_replay_and_store_failure_fail_closed(self):
        with patch.object(v, 'remember', side_effect=sqlite3.OperationalError('locked')):
            with self.assertRaises(sqlite3.OperationalError):
                await self.confirm()
        self.add.assert_not_awaited()
        self.add.side_effect = OSError('response lost')
        with self.assertRaises(OSError):
            await self.confirm()
        self.service = v.WelcomeVerification()
        with self.assertRaises(v.CheckFailed):
            await self.confirm()
        self.add.assert_awaited_once()
