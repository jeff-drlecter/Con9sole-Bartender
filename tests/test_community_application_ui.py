"""Real directory commands and views, synthetic members and an isolated database."""
import asyncio
from datetime import datetime, timezone
from uuid import uuid4
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as N
import unittest
from unittest.mock import AsyncMock, patch

import discord
import config
from cogs.community_directory import CommunityDirectory
from features import community_applications as store, game_ids
from features.community_details import EMPTY
from features.community_directory import Directory
import test_community_directory as commands
import test_community_scope as scope


class AdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dm = self.enterContext(patch.object(discord.Member, 'send', autospec=True))
        f = self.f = scope.DirectoryScopeTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.fresh = f.make_guild()
        self.channel = scope.SHARED
        for guild in (f.guild, self.fresh):
            role = discord.Role(guild=guild, state=f.state, data=dict(
                id=str(config.VERIFIED_ROLE_ID), name='Verified', permissions='0'))
            guild._roles[role.id] = role
            for uid in (100, 200, 300, 400, 999):
                member = f.member([str(role.id), '77'], guild=guild, uid=uid)
                member.joined_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
                guild._add_member(member)

        async def fetch(guild, uid):
            return guild.get_member(uid)

        self.enterContext(patch.object(discord.Guild, 'fetch_member', fetch))
        bot = N(fetch_guild=AsyncMock(return_value=self.fresh), get_cog=f.cog.bot.get_cog)
        self.cog = CommunityDirectory(bot)
        root = Path(self.enterContext(TemporaryDirectory()))
        for module in (store, game_ids):
            self.enterContext(patch.object(module, 'STATS_DB', root/'stats.sqlite3'))
        self.directory = self.cog.directory = Directory(root/'directory.json', scope.GID)
        for key, game, pic in (('team-a','EA SPORTS FC',200),('team-b','Where Winds Meet',400)):
            card = self.directory.save(key, create=True, game=game, name=key.upper(),
                                       pic_id=100, status='open', notes='')
            self.directory.details.change(card, EMPTY, jobs={'review': {'uid': pic, 'accepted': True}})
        game_ids.save(scope.GID, 300, 'ea', 'Private_FC')
        game_ids.save(scope.GID, 300, 'wwm', '00123456')

    def interaction(self, uid):
        self.actor = self.f.guild.get_member(uid)
        self.contact = self.f.guild.get_member(100)
        it = commands.DirectoryCommandTests.interaction(self)
        it.guild, it.user = self.f.guild, self.actor
        it.channel_id = self.channel
        it.channel = it.guild.get_channel(self.channel)
        return it

    def response(self, it):
        if it.response.send_modal.called:
            return it.response.send_modal.await_args.args[0]
        reply = it.followup.send.await_args or it.response.send_message.await_args
        self.assertTrue(reply.kwargs['ephemeral'])
        self.assertEqual(reply.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        self.text = reply.args[0] if reply.args else ''
        view = reply.kwargs.get('view')
        if view:
            self.assertNotIn('Private_FC', str(view.to_components()))
            self.assertNotIn('00123456', str(view.to_components()))
        return view

    async def directory_view(self, uid, key=None):
        it = self.interaction(uid)
        await self.cog.list_cards.callback(self.cog, it)
        view = self.response(it)
        if key:
            return await self.act(uid, view, '選擇公會查看聯絡卡', key)
        return view

    async def act(self, uid, view, label, value=None):
        it = self.interaction(uid)
        control = next(b for b in view.children if (getattr(b,'label',None) or getattr(b,'placeholder',None)) == label)
        if await view.interaction_check(it):
            if value is not None:
                control._values = [value]
            try:
                await control.callback(it)
            except (ValueError, PermissionError) as exc:
                await view.on_error(it, exc, control)
        return self.response(it)

    async def modal(self, uid, form, *values):
        it = self.interaction(uid)
        for label, value in zip(form.children, values, strict=True):
            field = label.component
            if isinstance(field, discord.ui.Select):
                field._values = [value]
            else:
                field._value = value
        try:
            await form.on_submit(it)
        except ValueError as exc:
            await form.on_error(it, exc)
        return self.response(it)

    async def enable(self, key='team-a', provider='ea'):
        card = await self.directory_view(999, key)
        settings = await self.act(999, card, '入會審批設定 (Beta)')
        form = await self.act(999, settings, '指定審批人及 ID 類型')
        confirm = await self.modal(999, form, provider, 'HK')
        await self.act(999, confirm, '確認授權此人審批')
        self.assertIn('已啟用', self.text)

    async def preview(self, key='team-a'):
        card = await self.directory_view(300, key)
        view = await self.act(300, card, '申請入會 (Beta)')
        return await self.act(300, view, '用我的主帳號預覽')

    async def inbox(self, pic=200, key='team-a'):
        return await self.act(pic, await self.directory_view(pic, key), '待批申請 (Beta)')

    async def results(self, owner=300):
        return await self.act(owner, await self.directory_view(owner), '我的申請 (Beta)')

    async def detail(self):
        queue = await self.inbox()
        self.assertNotIn('Private_FC', self.text)
        return await self.act(200, queue, '選擇待批編號，私人核對', queue.children[-1].options[0].value)

    def add_fc_clubs(self):
        fourth = 'ea-sports-fc-001'
        for key in ('1', '2', '3', fourth):
            card = self.directory.save(key, create=True, game='FC27', name='Club ' + key,
                                       pic_id=100, status='open', notes='')
            self.directory.details.change(card, EMPTY, jobs={'review': {'uid': 200, 'accepted': True}})
        return fourth

    async def test_withdraw_from_legacy_rows_without_numbered_receipts(self):
        fourth = self.add_fc_clubs()
        # Previous receipts did not include a request ID. The stored rows are unchanged.
        for key in ('1', fourth, 'team-b'):
            await self.enable(key, 'wwm' if key == 'team-b' else 'ea')
            await self.act(300, await self.preview(key), '同意分享並提交')
        labels = {'1': '公會原碼 1', fourth: '公會原碼 FC 001', 'team-b': '公會原碼 team-b'}
        identity = scope.GID, 300, game_ids.membership_key(self.f.guild.get_member(300))
        tokens = {row.key: row.request_id for row in store.mine(*identity)}
        self.assertEqual(set(tokens), set(labels))
        entry = await self.directory_view(300)
        with patch.object(self.directory, '_load', side_effect=AssertionError):
            view = await self.act(300, entry, '我的申請 (Beta)')
            results = self.text
            for key, label in labels.items():
                token = tokens[key]
                self.assertIn(label, next(line for line in results.splitlines() if token[:8] in line))
                option = next(o for o in view.children[-1].options if o.value == token)
                self.assertIn(label, option.label)
                self.assertIn(token[:8], option.label)
                confirm = await self.act(300, view, '選擇要撤回的申請', token)
                self.assertIn(label, self.text)
                self.assertIn(token[:8], self.text)
                self.assertNotIn(fourth, self.text)
                if key == '1':
                    target = confirm
            await self.act(300, target, '確認撤回')
        self.assertEqual({row.key: row.status for row in store.mine(*identity)},
                         {'1': 'withdrawn', fourth: 'pending', 'team-b': 'pending'})
        self.dm.assert_not_awaited()

    async def test_overlapping_fc_codes_use_the_same_receipt_through_withdrawal(self):
        fourth = self.add_fc_clubs()
        receipts = []
        for key, number in [('1', '001'), (fourth, '004')]:
            await self.enable(key)
            await self.act(300, await self.preview(key), '同意分享並提交')
            token = self._latest_result().request_id
            receipts.append(token)
            self.assertIn('ea-sports-fc-' + number, self.text)
            self.assertIn(token[:8], self.text)
        view = await self.results()
        self.assertNotIn(fourth, self.text)
        for token in receipts:
            self.assertIn(token[:8], self.text)
        select = view.children[-1]
        token = receipts[1]
        option = next(item for item in select.options if item.value == token)
        self.assertIn(token[:8], option.label)
        self.assertNotIn(fourth, option.label)
        with patch.object(self.directory, 'display_details', side_effect=AssertionError):
            confirm = await self.act(300, view, '選擇要撤回的申請', token)
            self.assertIn(token[:8], self.text)
            self.assertNotIn(fourth, self.text)
            await self.act(300, confirm, '確認撤回')
        await self.inbox(key='1')
        self.assertIn('待批 1', self.text)
        await self.inbox(key=fourth)
        self.assertIn('待批 0', self.text)
        self.dm.assert_not_awaited()

    async def test_approve_then_reject_reapplication(self):
        await self.enable()
        nonces = set()
        for button, result in (('已在遊戲內批准','PIC 已確認'), ('拒絕','未能接納')):
            self.dm.reset_mock()
            preview = await self.preview()
            self.assertIn('私訊你一次', self.text)
            self.assertIn('Private_FC', self.text)
            self.assertNotIn('00123456', self.text)
            self.assertIn('<@200>', self.text)
            await self.act(300, preview, '同意分享並提交')
            self.assertNotIn('Private_FC', self.text)
            detail = await self.detail()
            self.assertIn('Private_FC', self.text)
            confirm = await self.act(200, detail, button)
            self.assertIn('Private_FC', self.text)
            self.assertIn('助手會嘗試私訊對方一次', self.text)
            self.dm.assert_not_awaited()
            await self.act(200, confirm, '確認' + button)
            self.assertNotIn('Private_FC', self.text)
            self.dm.assert_awaited_once()
            args, kwargs = self.dm.await_args
            self.assertIs(args[0], self.fresh.get_member(300))
            token = self._latest_result().request_id
            outcome = '未獲接納' if button == '拒絕' else '已獲批准'
            self.assertEqual(args[1], f'你的入會申請（{token[:8]}）{outcome}。可到公會列表的「我的申請」查看結果。')
            self.assertEqual(kwargs['allowed_mentions'].to_dict(), {'parse': []})
            self.assertEqual(set(kwargs), {'allowed_mentions', 'nonce'})
            self.assertLessEqual(len(kwargs['nonce']), 25)
            nonces.add(kwargs['nonce'])
            await self.results()
            self.assertIn(result, self.text)
            self.assertNotIn('Private_FC', self.text)
            await self.results(999)
            self.assertNotIn(result, self.text)
            await self.act(300, preview, '同意分享並提交')
            await self.inbox()
            self.assertIn('待批 0', self.text)
            self.dm.assert_awaited_once()
        self.assertEqual(len(nonces), 2)

    def _latest_result(self):
        return store.mine(scope.GID, 300, game_ids.membership_key(self.f.guild.get_member(300)))[0]

    async def test_refused_or_unknown_delivery_does_not_reopen_or_retry(self):
        await self.enable()
        for failure in (discord.Forbidden(N(status=403, reason='closed'), 'Private_FC'), TimeoutError('Private_FC')):
            self.dm.reset_mock()
            self.dm.side_effect = failure
            await self.act(300, await self.preview(), '同意分享並提交')
            confirm = await self.act(200, await self.detail(), '拒絕')
            with self.assertLogs('features.community_application_ui', level='WARNING') as logs:
                await self.act(200, confirm, '確認拒絕')
            self.assertNotIn('Private_FC', str(logs.output))
            self.assertEqual(self.text, '已記錄決定。申請人可在「我的申請」查看結果。')
            await self.act(200, confirm, '確認拒絕')
            await self.results()
            self.assertIn('未能接納', self.text)
            self.dm.assert_awaited_once()

    async def test_decision_committed_before_dm_and_second_click_cannot_send(self):
        await self.enable()
        await self.act(300, await self.preview(), '同意分享並提交')
        approve = await self.act(200, await self.detail(), '已在遊戲內批准')
        reject = await self.act(200, await self.detail(), '拒絕')
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold(*args, **kwargs):
            entered.set()
            await release.wait()

        self.dm.side_effect = hold
        click = asyncio.create_task(self.act(200, approve, '確認已在遊戲內批准'))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            self.assertEqual(self._latest_result().status, 'approved')
            await self.act(200, reject, '確認拒絕')
            await self.results()
            self.assertIn('PIC 已確認', self.text)
        finally:
            release.set()
            await click
        self.dm.assert_awaited_once()

    async def test_old_preview_promise_and_expiry_no_dm(self):
        await self.enable()
        team = (scope.GID, 'team-a', 1)
        joined = game_ids.membership_key(self.f.guild.get_member(300))
        store.submit(*team, store.config(*team), 300, joined, 'Private_FC', uuid4().hex)
        await self.act(200, await self.act(200, await self.detail(), '拒絕'), '確認拒絕')
        await self.results()
        self.assertIn('未能接納', self.text)
        await self.act(300, await self.preview(), '同意分享並提交')
        confirm = await self.act(200, await self.detail(), '拒絕')
        await self.act(999, confirm, '確認拒絕')
        self.assertEqual(self._latest_result().status, 'pending')
        with patch.object(store, 'time') as clock:
            clock.time.return_value = datetime.now().timestamp() + store.TTL + 1
            await self.act(200, confirm, '確認拒絕')
            self.assertEqual(self._latest_result().status, 'expired')
        self.dm.assert_not_awaited()

    async def test_switch_game_cancel_and_withdraw_prevent_replay(self):
        await self.enable()
        await self.enable('team-b', 'wwm')
        old = await self.preview()
        new = await self.preview('team-b')
        self.assertIn('00123456', self.text)
        self.assertNotIn('Private_FC', self.text)
        self.assertIn('<@400>', self.text)
        await self.act(300, old, '同意分享並提交')
        await self.act(300, new, '取消')
        await self.act(300, new, '同意分享並提交')
        await self.inbox()
        self.assertIn('待批 0', self.text)
        await self.inbox(400, 'team-b')
        self.assertIn('待批 0', self.text)
        await self.act(300, await self.preview(), '同意分享並提交')
        decision = await self.act(200, await self.detail(), '拒絕')
        results = await self.results()
        token = results.children[-1].options[0].value
        withdraw = await self.act(300, results, '選擇要撤回的申請', token)
        await self.act(300, withdraw, '確認撤回')
        await self.act(200, decision, '確認拒絕')
        await self.results()
        self.assertIn('已撤回', self.text)
        self.assertNotIn('未能接納', self.text)
        self.dm.assert_not_awaited()

    async def test_role_only_not_enough_and_double_check(self):
        card = await self.directory_view(200, 'team-a')
        await self.act(200, card, '待批申請 (Beta)')
        self.assertNotIn('待批 0', self.text)
        await self.enable()
        await self.act(300, await self.preview(), '同意分享並提交')
        inbox = await self.inbox()
        token = inbox.children[-1].options[0].value
        for uid in (999,100,300,400):
            await self.act(uid, inbox, '選擇待批編號，私人核對', token)
            self.assertNotIn('Private_FC', self.text)
        detail = await self.detail()
        confirm = await self.act(200, detail, '拒絕')
        self.channel = scope.WWM
        await self.act(200, confirm, '確認拒絕')
        self.channel = scope.FC
        del self.fresh.get_member(200)._roles[:]
        await self.act(200, inbox, '選擇待批編號，私人核對', token)
        self.assertNotIn('Private_FC', self.text)
        await self.act(200, confirm, '確認拒絕')
        await self.results()
        self.assertIn('待遊戲內核對', self.text)
        self.dm.assert_not_awaited()

    async def test_one_time_entry_and_revoke_after_private_preview(self):
        await self.enable()
        start = await self.act(300, await self.directory_view(300, 'team-a'), '申請入會 (Beta)')
        form = await self.act(300, start, '只填今次的 ID')
        preview = await self.modal(300, form, 'OneTime_ID')
        self.assertIn('OneTime_ID', self.text)
        await self.act(300, preview, '同意分享並提交')
        self.assertEqual(game_ids.application_primary(scope.GID,300,'ea')[0], 'Private_FC')
        inbox = await self.inbox()
        token = inbox.children[-1].options[0].value
        self.directory.save('team-a', archived=True)
        await self.act(200, inbox, '選擇待批編號，私人核對', token)
        self.assertNotIn('OneTime_ID', self.text)
        await self.results()
        self.assertIn('原申請已停止', self.text)

    async def test_reviewer_contact_withdrawal_and_old_decision(self):
        await self.enable()
        await self.act(300, await self.preview(), '同意分享並提交')
        confirm = await self.act(200, await self.detail(), '已在遊戲內批准')
        contact = await self.directory_view(200, 'team-a')
        choices = await self.act(200, contact, '我的分工')
        await self.act(200, choices, '選擇同意、婉拒或取消列名', 'remove-review')
        await self.act(200, confirm, '確認已在遊戲內批准')
        await self.results()
        self.assertIn('原申請已停止', self.text)
        self.assertNotIn('已確認在遊戲內批准', self.text)

    async def test_rejoin_needs_fresh_consent_and_old_pic_page_cannot_decide(self):
        await self.enable()
        await self.act(300, await self.preview(), '同意分享並提交')
        old = await self.act(200, await self.detail(), '拒絕')
        self.fresh.get_member(300).joined_at = datetime(2026, 5, 1, tzinfo=timezone.utc)
        card = await self.directory_view(300, 'team-a')
        self.assertIsNone(await self.act(300, card, '申請入會 (Beta)'))
        await self.inbox()
        self.assertIn('待批 1', self.text)
        self.f.guild.get_member(300).joined_at = self.fresh.get_member(300).joined_at
        await self.results()
        self.assertIn('目前沒有申請', self.text)
        card = await self.directory_view(300, 'team-a')
        start = await self.act(300, card, '申請入會 (Beta)')
        self.assertIsNotNone(start)
        self.assertNotIn('Private_FC', self.text)
        await self.inbox()
        self.assertIn('待批 0', self.text)
        form = await self.act(300, start, '只填今次的 ID')
        preview = await self.modal(300, form, 'Rejoin_FC')
        await self.act(300, preview, '同意分享並提交')
        await self.act(200, old, '確認拒絕')
        await self.detail()
        self.assertIn('Rejoin_FC', self.text)
        self.assertNotIn('Private_FC', self.text)

    async def test_pic_rejoins_or_applicant_leaves_while_reviewing(self):
        await self.enable()
        await self.act(300, await self.preview(), '同意分享並提交')
        inbox = await self.inbox()
        token = inbox.children[-1].options[0].value
        for uid in (200,300):
            member = self.fresh.get_member(uid)
            before = member.joined_at
            member.joined_at = datetime(2026, 5, 1, tzinfo=timezone.utc)
            await self.act(200, inbox, '選擇待批編號，私人核對', token)
            self.assertNotIn('Private_FC', self.text)
            member.joined_at = before
        self.f.guild._remove_member(self.f.guild.get_member(300))
        await self.act(200, inbox, '選擇待批編號，私人核對', token)
        self.assertNotIn('Private_FC', self.text)

    async def test_closing_recruitment_stops_old_preview_even_after_reopening(self):
        await self.enable()
        preview = await self.preview()
        self.directory.save('team-a', status='closed')
        self.directory.save('team-a', status='open')
        await self.enable()
        await self.act(300, preview, '同意分享並提交')
        await self.inbox()
        self.assertIn('待批 0', self.text)

    async def test_admin_must_still_have_edit_permission_on_confirmation(self):
        settings = await self.act(999, await self.directory_view(999, 'team-a'), '入會審批設定 (Beta)')
        form = await self.act(999, settings, '指定審批人及 ID 類型')
        confirm = await self.modal(999, form, 'ea', 'HK')
        self.f.guild.owner_id = self.fresh.owner_id = 100
        await self.act(999, confirm, '確認授權此人審批')
        self.assertIsNone(store.config(scope.GID, 'team-a', 1))

    async def test_departed_reviewer_is_anonymous_but_grant_can_be_disabled(self):
        await self.enable()
        for guild in (self.f.guild, self.fresh):
            guild._remove_member(guild.get_member(200))
        settings = await self.act(999, await self.directory_view(999, 'team-a'), '入會審批設定 (Beta)')
        self.assertNotIn('200', self.text)
        self.assertNotIn('已啟用', self.text)
        await self.act(999, settings, '停用並撤銷待批申請')
        self.assertIsNone(store.config(scope.GID, 'team-a', 1))

    async def test_primary_changed_or_deleted_requires_another_preview(self):
        await self.enable()
        for replacement in ('Private_FC', 'Updated_ID', ''):
            preview = await self.preview()
            game_ids.save(scope.GID, 300, 'ea', replacement)
            await self.act(300, preview, '同意分享並提交')
            self.assertTrue(preview.is_finished())
            await self.inbox()
            self.assertIn('待批 0', self.text)

    async def test_pending_prevents_preview_and_withdrawal_does_not_rearm_it(self):
        await self.enable()
        old = await self.preview()
        await self.act(300, old, '同意分享並提交')
        card = await self.directory_view(300, 'team-a')
        self.assertIsNone(await self.act(300, card, '申請入會 (Beta)'))
        self.assertIn('我的申請', self.text)
        results = await self.results()
        token = results.children[-1].options[0].value
        withdraw = await self.act(300, results, '選擇要撤回的申請', token)
        await self.act(300, withdraw, '確認撤回')
        await self.act(300, old, '同意分享並提交')
        await self.inbox()
        self.assertIn('待批 0', self.text)

    async def test_delayed_confirmation_cannot_restore_concurrently_withdrawn_application(self):
        await self.enable()
        preview = await self.preview()
        entered, resume = asyncio.Event(), asyncio.Event()
        async def hold(*args):
            entered.set()
            await resume.wait()
            return self.fresh
        self.cog.bot.fetch_guild.side_effect = hold
        click = asyncio.create_task(self.act(300, preview, '同意分享並提交'))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            self.assertTrue(preview.is_finished())
            self.cog.bot.fetch_guild.side_effect = None
            team = (scope.GID, 'team-a', 1)
            joined = game_ids.membership_key(self.f.guild.get_member(300))
            token = uuid4().hex
            store.submit(*team, store.config(*team), 300, joined, 'Private_FC', token)
            withdraw = await self.act(300, await self.results(), '選擇要撤回的申請', token)
            await self.act(300, withdraw, '確認撤回')
        finally:
            resume.set()
            await click
        await self.act(300, preview, '同意分享並提交')
        await self.inbox()
        self.assertIn('待批 0', self.text)
        await self.results()
        self.assertIn('已撤回', self.text)
