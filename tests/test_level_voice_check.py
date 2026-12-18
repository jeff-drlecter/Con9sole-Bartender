import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock,MagicMock,patch
from cogs.community_levels import CommunityLevels
from features.community_levels import Ledger

class VoiceCheckTests(unittest.IsolatedAsyncioTestCase):
    async def test_diagnostic_reports_stopped_loop_and_preserves_clock_and_xp(self):
        with tempfile.TemporaryDirectory() as temp:
            cog=CommunityLevels(MagicMock());cog.ledger=Ledger(Path(temp)/'live');cog.cfg=cog.ledger.configure(1,mode='preview')
            cog.guard=AsyncMock(return_value=True);cog.gateway_confirmed=True;cog.bot.is_ready.return_value=True
            task=MagicMock();task.done.return_value=True;task.cancelled.return_value=False;task.exception.return_value=TypeError('test failure')
            cog.voice_tick=MagicMock();cog.voice_tick.get_task.return_value=task;cog.voice_tick.is_running.return_value=False;cog.voice_tick.failed.return_value=True
            state=types.SimpleNamespace(self_deaf=False,deaf=False,afk=False,suppress=False)
            members=[types.SimpleNamespace(id=uid,bot=False,roles=[],voice=state) for uid in (10,11)]
            channel=types.SimpleNamespace(id=3,name='call',parent_id=None,category_id=None,members=members,permissions_for=lambda u:types.SimpleNamespace(view_channel=True))
            guild=types.SimpleNamespace(id=1,voice_channels=[channel],stage_channels=[],afk_channel=None)
            channel.category=None
            channel.voice_states={m.id:m.voice for m in members}
            guild.unavailable=False
            cog.bot.get_guild.return_value=guild
            user=types.SimpleNamespace(id=1,guild_permissions=types.SimpleNamespace(administrator=True))
            guild.get_member=lambda uid:user
            guild.get_channel=lambda cid:channel
            inter=types.SimpleNamespace(guild=guild,guild_id=1,followup=types.SimpleNamespace(send=AsyncMock()),user=user)
            cog.voice_clock={(3,10):300,(3,11):300};before=dict(cog.voice_clock)
            with patch('cogs.community_levels.time',monotonic=lambda:350):await cog.voice_check.callback(cog,inter)
            text=inter.followup.send.call_args.args[0]
            self.assertIn('TypeError: test failure',text);self.assertIn('有效 2',text);self.assertIn('計時已暫停',text);self.assertNotIn('50秒',text)
            self.assertTrue(inter.followup.send.call_args.kwargs['ephemeral'])
            self.assertEqual(cog.voice_clock,before);self.assertEqual(cog.ledger.profile(1,10)['voice'],0)

    async def test_actual_discord_guild_public_afk_property_supports_timer(self):
        import discord
        guild=object.__new__(discord.Guild);guild._channels={};guild._afk_channel_id=None
        self.assertFalse(hasattr(guild,'afk_channel_id'))
        cog=CommunityLevels(MagicMock());cog.cfg=dict(excluded_roles=[],excluded_channels=[])
        state=types.SimpleNamespace(self_deaf=False,deaf=False,afk=False,suppress=False)
        members=[types.SimpleNamespace(id=uid,bot=False,roles=[],voice=state) for uid in (10,11)]
        channel=types.SimpleNamespace(id=3,guild=guild,parent_id=None,category_id=None,members=members)
        self.assertEqual(cog.reconcile_voice_members(channel,100),members)
        self.assertEqual(cog.voice_clock,{(3,10):100,(3,11):100})
        guild._channels={3:channel};guild._afk_channel_id=3
        self.assertEqual(cog.reconcile_voice_members(channel,200),[])
        self.assertEqual(cog.voice_clock,{})

class VoiceReportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        ns = types.SimpleNamespace
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.cog = cog = CommunityLevels(MagicMock())
        cog.ledger = Ledger(Path(temp)/'ledger')
        cog.cfg = cog.ledger.configure(1, mode='preview')
        cog.guard = AsyncMock(return_value=True)
        cog.gateway_confirmed = True
        cog.bot.is_ready.return_value = True
        cog.voice_tick = MagicMock()
        cog.voice_tick.failed.return_value = False
        cog.voice_tick.is_running.return_value = True
        cog.voice_tick.get_task.return_value = None
        viewer = ns(id=1, guild_permissions=ns(administrator=False, manage_guild=True))
        self.guild = guild = ns(voice_channels=[], stage_channels=[], afk_channel=None)
        guild.unavailable = False
        cog.bot.get_guild.return_value = guild
        guild.get_member = lambda uid: viewer
        guild.get_channel = lambda cid: next((c for c in guild.voice_channels+guild.stage_channels if c.id==cid), None)
        self.inter = ns(guild=guild, guild_id=1, user=viewer, followup=ns(send=AsyncMock()))

    def room(self, cid, ids, *, visible=True, stage=False):
        ns = types.SimpleNamespace
        members = [ns(id=uid, bot=False, roles=[], voice=ns(self_deaf=False, deaf=False, afk=False,
                      suppress=False, self_stream=False)) for uid in ids]
        cat = ns(name='EA SPORTS FC', permissions_for=lambda u: ns(view_channel=True))
        room = ns(id=cid, name='小隊', members=members, category=cat, category_id=2,
                  voice_states={m.id:m.voice for m in members},
                  permissions_for=lambda u: ns(view_channel=visible))
        (self.guild.stage_channels if stage else self.guild.voice_channels).append(room)
        return room

    async def report(self, page=1):
        self.inter.followup.send.reset_mock()
        with patch('cogs.community_levels.time', monotonic=lambda:350):
            await self.cog.voice_check.callback(self.cog, self.inter, page)
        self.inter.followup.send.assert_awaited_once()
        call = self.inter.followup.send.call_args
        self.assertTrue(call.kwargs['ephemeral'])
        self.assertEqual(call.kwargs['allowed_mentions'].to_dict()['parse'], [])
        text = call.args[0]
        self.assertLessEqual(len(text.encode('utf-16-le'))//2, 1900)
        return text

    async def test_waiting_active_paused_and_disconnected(self):
        room = self.room(3, [10, 11])
        room.members[0].voice.self_stream = True
        self.cog.share_windows[3,10] = types.SimpleNamespace(start=320)
        self.cog.voice_clock[3,10] = 300
        text = await self.report()
        self.assertIn('EA SPORTS FC / 小隊', text)
        self.assertIn('計時 50秒 · 分享畫面 30秒', text)
        self.assertIn('等待開始計時', text)
        room.members[1].voice.self_deaf = True
        text = await self.report()
        self.assertIn('真人 2，有效 1', text)
        self.assertIn('計時 50秒 · 分享畫面 30秒', text)
        self.assertIn('已關閉接收語音', text)
        room.members[0].voice.self_stream = False
        text = await self.report()
        self.assertIn('等待第 2 位', text)
        self.assertNotIn('50秒', text)
        self.assertNotIn('30秒', text)
        room.members[1].voice.self_deaf = False
        self.cog.cfg['mode'] = 'off'
        self.assertIn('計時已暫停', await self.report())
        self.cog.gateway_confirmed = False
        self.assertIn('無法判斷是否空閒', await self.report())
        self.assertEqual(self.cog.voice_clock, {(3,10):300})

    async def test_solo_stream_report_keeps_real_count_and_is_read_only(self):
        room = self.room(3, [10])
        room.guild = self.guild
        member = room.members[0]
        self.assertIn('等待第 2 位', await self.report())
        member.voice.self_stream = True
        self.cog.reconcile_voice_members(room, 300)
        text = await self.report()
        self.assertIn('1 間語音房或舞台有人 · 真人 1 人', text)
        self.assertIn('真人 1，有效 1', text)
        self.assertIn('計時 50秒 · 分享畫面 50秒', text)
        self.assertNotIn('等待第 2 位', text)
        self.assertEqual(self.cog.voice_clock, {(3, 10): 300})
        self.assertEqual(self.cog.share_windows[3, 10].start, 300)
        self.assertEqual(self.cog.ledger.profile(1, 10)['voice'], 0)
        self.guild.afk_channel = room
        self.assertIn('AFK 頻道', await self.report())

    async def test_pages_stage_visibility_and_single_batch(self):
        self.room(1, [999], visible=False)
        self.room(2, [888]).members[0].bot = True
        self.room(3, range(10, 19))
        stage = self.room(4, [23], stage=True)
        stage.members[0].voice.suppress = True
        stage.category.permissions_for = lambda u: types.SimpleNamespace(view_channel=False)
        stage.category.name = 'hidden'
        with patch.object(self.cog.ledger, 'voice_totals', return_value={18:175}) as totals:
            first = await self.report()
            totals.assert_called_once_with(1, list(range(10, 18)))
            self.assertIn('2 間語音房或舞台有人 · 真人 10 人', first)
            self.assertIn('第 1/2 頁', first)
            self.assertNotIn('<@18>', first)
            second = await self.report(2)
            totals.assert_called_with(1, [18,23])
            self.assertIn('語音XP 175', second)
            self.assertIn('舞台聽眾', second)
            self.assertIn('第 2/2 頁', second)
            for token in ('hidden', '<@888>', '<@999>'):
                self.assertNotIn(token, first+second)

    async def test_short_names_and_worst_case_message_budget(self):
        for cid in range(8):
            room = self.room(cid, [10**19 + cid])
            room.name = '🎲'*80
            room.category.name = '*'*100
        with patch.object(self.cog.ledger, 'voice_totals', return_value={10**19+i:10**18 for i in range(8)}):
            self.assertIn('<@10000000000000000007>', await self.report())

    async def test_permission_revoked_while_reading(self):
        room = self.room(3, [10,11])
        for attr in (room, room.category):
            def revoke(*args):
                attr.permissions_for = lambda u: types.SimpleNamespace(view_channel=False)
                return {}
            original = attr.permissions_for
            with patch.object(self.cog.ledger, 'voice_totals', side_effect=revoke):
                self.assertEqual(await self.report(), '房間或權限已變更，請重新查詢。')
            attr.permissions_for = original

    async def test_hidden_and_afk(self):
        self.room(1, [900], visible=False)
        self.assertIn('0 間語音房或舞台有人', await self.report())
        self.guild.afk_channel = self.room(2, [10,11])
        text = await self.report()
        self.assertIn('AFK 頻道', text)
        self.assertIn('有效 0', text)
        self.assertNotIn('<@900>', text)

    async def test_new_occupancy_cannot_return_an_empty_snapshot(self):
        def join(*args):
            self.room(4, [10])
            return {}
        with patch.object(self.cog.ledger, 'voice_totals', side_effect=join):
            self.assertEqual(await self.report(), '房間或權限已變更，請重新查詢。')

    async def test_lost_admin_gets_no_details(self):
        self.room(4, [10])
        def revoke(*args):
            self.inter.user.guild_permissions.manage_guild = False
            return {}
        with patch.object(self.cog.ledger, 'voice_totals', side_effect=revoke):
            self.assertIn('無法判斷是否空閒', await self.report())

    async def test_missing_member_fails_closed_before_query(self):
        hidden = self.room(1, [], visible=False)
        hidden.voice_states[11] = object()
        self.assertIn('真人 0 人', await self.report())
        stage = self.room(2, [], stage=True)
        stage.voice_states[123456789] = object()
        with patch.object(self.cog.ledger, 'voice_totals') as totals:
            text = await self.report()
            self.assertIn('無法判斷是否空閒', text)
            self.assertNotIn('123456789', text)
            self.assertNotIn('真人 0 人', text)
            totals.assert_not_called()

    async def test_unavailable_or_replaced_guild_never_returns_stale_results(self):
        room = self.room(3, [10,11])
        for obj, attr, value in [(self.guild,'unavailable',True),
                                 (self.cog.bot.get_guild,'return_value',MagicMock()),
                                 (room,'voice_states',{}), (self.cog,'gateway_confirmed',False)]:
            with self.subTest(attr=attr):
                original = getattr(obj,attr)
                def change(*args):
                    setattr(obj,attr,value)
                    return {10:780}
                with patch.object(self.cog.ledger, 'voice_totals', side_effect=change) as totals:
                    for _ in range(2):
                        text = await self.report()
                        self.assertIn('無法判斷是否空閒', text)
                        self.assertNotIn('<@', text)
                        self.assertNotIn('780', text)
                    totals.assert_called_once()
                setattr(obj,attr,original)

    async def test_scoped_ledger(self):
        from core.sqlite_storage import connect_sqlite
        ledger = self.cog.ledger
        with connect_sqlite(ledger.path) as db:
            db.executemany('INSERT INTO xp(guild,user,voice) VALUES(?,?,?)', [(1,10,80),(1,11,20),(2,10,15)])
        self.assertEqual(ledger.voice_totals(1, [10,12]), {10:80})
        self.assertEqual(ledger.voice_totals(1, []), {})
