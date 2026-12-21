"""Replay the existing guild command with two synthetic Discord memberships and no transport."""
import asyncio
from datetime import datetime, timezone
import hashlib
from types import SimpleNamespace as N
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import discord

import config
from cogs.community_directory import CommunityDirectory
from features import community_demo as demo
from features.community_application_ui import RESULTS
import test_community_scope as scope

HOST, GUEST = 999, 200


class PairTests(IsolatedAsyncioTestCase):
    def setUp(self):
        f = scope.DirectoryScopeTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.guild = f.guild
        f.add(25, '功能測試區')
        self.channel = f.add(demo.CHANNEL, '驗收手記', 25)
        f.add(config.SQUAD_TEST_CHANNEL_ID, '體驗交流', 25)
        self.fresh = f.make_guild()
        for guild in (self.guild, self.fresh):
            role = discord.Role(guild=guild, state=f.state, data=dict(
                id=str(config.VERIFIED_ROLE_ID), name='Verified', permissions='0'))
            guild._roles[role.id] = role
            for uid in (HOST, GUEST, 300):
                m = f.member([str(role.id)], uid=uid, guild=guild)
                m.joined_at = datetime(2025, 1, 1, tzinfo=timezone.utc)
                if uid == HOST:
                    m._user.name = 'fixture-owner'
                guild._add_member(m)
        self.source = discord.TextChannel(state=f.state, guild=self.fresh, data=dict(
            id=str(demo.CHANNEL), type=0, name='驗收手記', position=0, parent_id='25', permission_overwrites=[]))
        self.enterContext(patch.object(discord.Guild, 'fetch_channel', AsyncMock(return_value=self.source)))
        self.enterContext(patch.object(discord.Guild, 'fetch_member', AsyncMock(side_effect=self.fresh.get_member)))
        self.enterContext(patch.object(demo, 'OWNER', hashlib.sha256(b'fixture-owner').hexdigest()))
        self.enterContext(patch.object(demo, 'GUEST', hashlib.sha256(f'{config.GUILD_ID}/{GUEST}'.encode()).hexdigest()))
        self.enterContext(patch('features.community_applications.connect_sqlite', side_effect=AssertionError))
        self.enterContext(patch('features.game_ids.application_primary', side_effect=AssertionError))
        self.bot = N(is_ready=lambda: True, fetch_guild=AsyncMock(return_value=self.fresh))
        self.cog = CommunityDirectory(self.bot)
        self.cog.directory = None
        self.addCleanup(self.cog.cog_unload)
        self.pages = {}
        self.counter = 0

    def interaction(self, uid, *, component=False):
        actor = self.guild.get_member(uid)
        response = N(defer=AsyncMock(), is_done=lambda: bool(response.defer.await_count), send_message=AsyncMock())
        i = N(guild=self.guild, guild_id=self.guild.id, channel=self.channel, channel_id=self.channel.id,
              type=discord.InteractionType.application_command, user=actor, response=response,
              followup=N(send=AsyncMock()), edit_original_response=AsyncMock())
        if component:
            i.type = discord.InteractionType.component
            i.message = N(flags=N(ephemeral=True), id=self.pages[uid].id, interaction_metadata=N(user=actor))
        return i

    async def send(self, uid, action=None, *, denied=False, interaction=None):
        i = interaction or self.interaction(uid, component=action is not None)
        if action:
            mid = i.message.id
        else:
            self.counter += 1
            mid = self.counter
        i.edit_original_response.return_value = N(id=mid)
        if action:
            await action(i)
        else:
            await CommunityDirectory.show.callback(self.cog, i, key='雙人驗收')
            i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        if denied:
            i.edit_original_response.assert_not_awaited()
            called = i.followup.send if i.response.is_done() else i.response.send_message
            called.assert_awaited_once_with(demo.DENIED, ephemeral=True, allowed_mentions=demo.MENTIONS)
            return
        i.response.send_message.assert_not_awaited()
        i.followup.send.assert_not_awaited()
        i.edit_original_response.assert_awaited_once()
        page = self.pages[uid] = N(id=mid, **i.edit_original_response.await_args.kwargs)
        self.assertEqual(page.allowed_mentions.to_dict(), {'parse': []})
        self.assertNotIn('<@', page.content)
        if page.view:
            self.assertLessEqual(len(page.content), 2000)
            self.assertLessEqual(len(page.view.to_components()), 5)
        return page

    def item(self, uid, label):
        return next(x for x in self.pages[uid].view.children if getattr(x, 'label', None) == label)

    async def click(self, uid, *labels):
        for label in labels:
            page = await self.send(uid, self.item(uid, label).callback)
        return page

    async def pair(self):
        await self.send(HOST)
        await self.click(HOST, '開始一次驗收')
        await self.send(GUEST)
        await self.click(HOST, '重新整理')
        return self.cog.demo.active

    async def test_nominate_accept_revoke_and_stale_consent(self):
        session = await self.pair()
        page = await self.click(HOST, '公會分工', '提名測試隊員')
        self.assertIn('未列名', page.content)
        self.assertIn('未列名', (await self.click(GUEST, '公會分工')).content)
        old = self.item(GUEST, '同意列名').callback
        await self.send(GUEST, old)
        self.assertIn('招募聯絡　測試隊員', self.pages[GUEST].content)
        self.assertIn('招募聯絡　測試隊員', (await self.click(HOST, '重新整理')).content)
        await self.click(GUEST, '取消列名')
        await self.send(GUEST, old, denied=True)
        self.assertEqual(session.jobs, {})
        self.assertIn('未列名', (await self.click(HOST, '重新整理')).content)

    async def test_application_switch_accounts_decide_and_withdraw(self):
        await self.pair()
        for status in ('approved', 'rejected', 'withdrawn'):
            await self.send(GUEST)
            page = await self.click(GUEST, '入會申請', '申請入會 (Beta)')
            self.assertIn('Demo_FC_01', page.content)
            old = self.item(GUEST, '同意分享並提交').callback
            await self.send(GUEST, old)
            await self.send(GUEST, old, denied=True)
            await self.send(HOST)
            review = await self.click(HOST, '入會申請', '核對申請')
            self.assertIn('Demo_FC_01', review.content)
            if status == 'withdrawn':
                await self.click(HOST, '拒絕')
                await self.click(GUEST, '我的申請', '撤回申請', '確認撤回')
                await self.send(HOST, self.item(HOST, '確認拒絕').callback, denied=True)
            else:
                label = '拒絕' if status == 'rejected' else '已在遊戲內批准'
                await self.click(HOST, label)
                old = self.item(HOST, '確認' + label).callback
                await self.send(HOST, old)
                await self.send(HOST, old, denied=True)
            await self.send(GUEST)
            mine = await self.click(GUEST, '入會申請', '我的申請')
            self.assertIn(RESULTS[status], mine.content)
            self.assertNotIn('Demo_FC_01', mine.content)
            await self.send(HOST)
            self.assertIn('待批 0', (await self.click(HOST, '入會申請')).content)

    async def test_owner_only_picker_replaces_private_source(self):
        session = await self.pair()
        original = self.pages[HOST].id
        view = (await self.click(HOST, '模擬房卡', '選擇公會')).view
        menu = view.children[0]
        self.assertEqual([v.value for v in menu.options], ['demo-fc'])
        menu._values = ['demo-fc']
        await self.send(GUEST, menu.callback, denied=True)
        self.assertIsNone(session.selected)
        await self.send(HOST, menu.callback)
        self.assertEqual(self.pages[HOST].id, original)
        self.assertEqual(session.selected, 'demo-fc')
        self.assertIn('不是模擬房主', (await self.click(GUEST, '模擬房卡', '選擇公會')).content)
        self.assertEqual(session.selected, 'demo-fc')
        page = await self.click(HOST, '選擇公會', '不選公會／移除公會')
        self.assertEqual(page.id, original)
        self.assertIsNone(session.selected)
        await self.send(HOST, menu.callback, denied=True)

    async def test_no_guest_start_other_account_wrong_zone_or_changed_permissions(self):
        await self.send(GUEST, denied=True)
        await self.send(300, denied=True)
        self.assertIsNone(self.cog.demo.active)
        session = await self.pair()
        await self.send(300, denied=True)
        await self.click(HOST, '公會分工')
        button = self.item(HOST, '提名測試隊員').callback
        for key, value in [('guild_id', 7), ('channel_id', 7)]:
            i = self.interaction(HOST, component=True)
            setattr(i, key, value)
            await self.send(HOST, button, interaction=i, denied=True)
        i = self.interaction(HOST, component=True)
        i.message.flags.ephemeral = False
        await self.send(HOST, button, interaction=i, denied=True)
        self.fresh.get_member(GUEST)._roles = discord.utils.SnowflakeList([])
        await self.send(HOST, button, denied=True)
        self.assertFalse(session.jobs)

    async def test_reentry_close_expiry_and_reload(self):
        session = await self.pair()
        previous = self.item(GUEST, '模擬房卡').callback
        await self.send(GUEST)
        await self.send(GUEST, previous, denied=True)
        old = self.item(GUEST, '入會申請').callback
        await self.click(HOST, '結束並清除')
        self.assertFalse(session.seats or session.pages or session.admission)
        self.assertIsNone(self.cog.demo.active)
        await self.send(GUEST, old, denied=True)
        session = await self.pair()
        await self.send(GUEST, old, denied=True)
        click = self.item(HOST, '模擬房卡').callback
        session.deadline = 0
        await self.send(HOST, click, denied=True)
        self.assertIsNone(self.cog.demo.active)
        session = await self.pair()
        click = self.item(HOST, '公會分工').callback
        self.cog.cog_unload()
        await self.send(HOST, click, denied=True)
        self.assertFalse(session.seats or session.admission)

    async def test_expire_while_awaiting_authorization_and_double_click(self):
        session = await self.pair()
        await self.click(HOST, '公會分工')
        action = self.item(HOST, '提名測試隊員').callback
        a, b = [self.interaction(HOST, component=True) for _ in range(2)]
        await asyncio.gather(action(a), action(b))
        self.assertEqual(a.edit_original_response.await_count + b.edit_original_response.await_count, 1)
        async def expire(_):
            session.finish()
            return self.fresh
        self.bot.fetch_guild.side_effect = expire
        await self.send(GUEST, self.item(GUEST, '公會分工').callback, denied=True)
        self.assertFalse(session.seats or session.admission or session.jobs)

    async def test_deadline_clears_without_new_click(self):
        loop = asyncio.get_running_loop()
        schedule = loop.call_later
        timers = []
        def capture(delay, callback, *args, **kwargs):
            if getattr(callback, '__func__', None) is demo.Round.finish:
                timers.append((delay, callback))
            return schedule(delay, callback, *args, **kwargs)
        with patch.object(loop, 'call_later', capture):
            session = await self.pair()
            await self.click(GUEST, '入會申請', '申請入會 (Beta)', '同意分享並提交')
            old = self.item(GUEST, '我的申請').callback
        self.assertEqual([delay for delay, _ in timers], [1200])
        timers[0][1]()
        self.assertIsNone(self.cog.demo.active)
        self.assertFalse(session.seats or session.pages or session.admission)
        await self.send(GUEST, old, denied=True)

    async def test_membership_replacement_channel_move_and_missing_coverage(self):
        session = await self.pair()
        await self.click(HOST, '公會分工')
        button = self.item(HOST, '提名測試隊員').callback
        self.source.category_id = 26
        await self.send(HOST, button, denied=True)
        self.source.category_id = 25
        self.bot.is_ready = lambda: False
        await self.send(HOST, button, denied=True)
        self.bot.is_ready = lambda: True
        self.fresh.get_member(GUEST).joined_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
        await self.send(HOST, button, denied=True)
        self.assertFalse(session.jobs)
