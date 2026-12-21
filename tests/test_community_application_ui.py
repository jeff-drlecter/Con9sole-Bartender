"""Real directory commands and views, synthetic members and an isolated database."""
from datetime import datetime, timezone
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

    async def test_approve_then_reject_reapplication(self):
        await self.enable()
        for button, result in (('已在遊戲內批准','PIC 已確認'), ('拒絕','未能接納')):
            preview = await self.preview()
            self.assertIn('Private_FC', self.text)
            self.assertNotIn('00123456', self.text)
            self.assertIn('<@200>', self.text)
            await self.act(300, preview, '同意分享並提交')
            self.assertNotIn('Private_FC', self.text)
            detail = await self.detail()
            self.assertIn('Private_FC', self.text)
            confirm = await self.act(200, detail, button)
            self.assertIn('Private_FC', self.text)
            await self.act(200, confirm, '確認' + button)
            self.assertNotIn('Private_FC', self.text)
            await self.results()
            self.assertIn(result, self.text)
            self.assertNotIn('Private_FC', self.text)
            await self.results(999)
            self.assertNotIn(result, self.text)
            await self.act(300, preview, '同意分享並提交')
            await self.inbox()
            self.assertIn('待批 0', self.text)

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

    async def test_one_time_entry_and_revoke_after_private_preview(self):
        await self.enable()
        start = await self.act(300, await self.directory_view(300, 'team-a'), '申請入會 (Beta)')
        form = await self.act(300, start, '只填今次的 ID')
        preview = await self.modal(300, form, 'OneTime_ID')
        self.assertIn('OneTime_ID', self.text)
        await self.act(300, preview, '同意分享並提交')
        self.assertEqual(game_ids.application_primary(scope.GID,300,'ea'), 'Private_FC')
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
