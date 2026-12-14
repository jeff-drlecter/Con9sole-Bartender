"""Synthetic offline evidence for the member-owned weekly recap entry point."""
from datetime import datetime
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import config
from core.private_source import SourceUnavailable
from core.sqlite_storage import connect_sqlite
from features import club_weekly_recap as recap
from features.community_outcomes import HK, Outcomes, window


def ts(value):
    return datetime.fromisoformat(value).replace(tzinfo=HK).timestamp()


NOW = ts('2026-12-10T12:00:00')
START, END = window('previous_week', NOW)


class WeeklyEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'outcomes.sqlite3'
        self.now = START - 86400
        self.store = Outcomes(self.path, clock=lambda: self.now)

    def see(self, sid, stamp, *, uid=10, guild=None, source=100, voice=200,
            origin='linked', test=False):
        self.now = stamp
        self.store.observe(config.GUILD_ID if guild is None else guild, sid, None,
                           [NS(id=uid, bot=False)], test=test,
                           source=dict(channel=source, voice=voice, origin=origin))

    def data(self, **kw):
        return recap.own_week(self.path, config.GUILD_ID, 10, NOW, **kw)

    def test_hk_full_week_and_year_boundary_are_half_open(self):
        self.see('before', START - 1)
        self.see('start', START)
        self.see('last', END - 1)
        self.see('current-week', END)
        data = self.data()
        self.assertEqual({r[0] for r in data['rows']}, {'start', 'last'})
        self.assertEqual((data['start'], data['end']),
                         (ts('2026-11-30T00:00:00'), ts('2026-12-07T00:00:00')))
        self.assertEqual(window('previous_week', ts('2027-01-04T00:00:00')),
                         (ts('2026-12-28T00:00:00'), ts('2027-01-04T00:00:00')))

    def test_own_only_unique_sessions_daily_visits_and_read_only_store(self):
        self.see('ongoing', START - 10)
        self.see('ongoing', START + 5)
        self.see('ongoing', START + 10)
        self.see('ongoing', START + 86401)
        self.see('second', START + 86402)
        self.see('other-owner', START + 30, uid=11)
        self.see('other-server', START + 30, guild=999)
        before = self.path.read_bytes()
        text = recap.render_week(self.data(), {100, 200})
        self.assertIn('**2 天 · 2 個不同語音場次**', text)
        self.assertIn('30/11、01/12', text)
        self.assertEqual(before, self.path.read_bytes())
        for private in ('ongoing', 'other-owner', 'other-server', '<@', '<#', 'retention', '再參與率'):
            self.assertNotIn(private, text)

    def test_test_unknown_origin_and_both_excluded_sources_remain_out(self):
        self.see('clean', START + 1)
        self.see('test', START + 2, test=True)
        self.see('unknown-origin', START + 3, origin='legacy')
        self.store.observe(config.GUILD_ID, 'legacy-no-source', None, [NS(id=10, bot=False)])
        self.see('excluded-source', START + 4, source=300)
        self.see('excluded-voice', START + 5, voice=400)
        data = self.data(excluded_channels=(300, 400))
        self.assertEqual({r[0] for r in data['rows']}, {'clean'})
        self.assertNotIn('1 天', recap.render_week(data, {100}))  # Both ends need current access.
        self.assertIn('沒有可顯示的到場觀測', recap.render_week(data, set()))

    def test_empty_and_partial_week_are_unknown_not_inactivity_or_success(self):
        text = recap.render_week(self.data(), set())
        self.assertIn('不代表你沒有參與', text)
        self.assertIn('未觀測部分未知', text)
        self.assertIn('不代表完成遊戲', text)
        with connect_sqlite(self.path) as db:
            db.execute("UPDATE outcome_meta SET stamp=? WHERE key='since'", (START + 3600,))
        text = recap.render_week(self.data(), set())
        self.assertIn('早於觀測起點', text)
        self.assertNotIn('0%', text)

    def test_bounded_evidence_and_unavailable_schema_fail_closed(self):
        self.see('one', START + 1)
        self.see('two', START + 2, voice=300)
        with patch.object(recap, 'MAX_ROWS', 1), self.assertRaises(ValueError):
            self.data()
        with patch.object(recap, 'MAX_CHANNELS', 2), self.assertRaises(ValueError):
            self.data()
        missing = Path(self.tmp.name) / 'missing.sqlite3'
        with self.assertRaises(sqlite3.Error):
            recap.own_week(missing, config.GUILD_ID, 10, NOW)
        self.assertFalse(missing.exists())


class WeeklyEntryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'outcomes.sqlite3'
        self.store = Outcomes(self.path, clock=lambda: START + 10)
        self.store.observe(config.GUILD_ID, 'member-private-session', None,
                           [NS(id=10, bot=False), NS(id=11, bot=False)],
                           source=dict(channel=100, voice=200, origin='natural'))
        self.member = MagicMock(spec=discord.Member)
        self.member.id = 10
        self.member.bot = self.member.pending = False
        self.member.roles = [NS(id=config.VERIFIED_ROLE_ID)]
        self.guild = NS(id=config.GUILD_ID, default_role=NS(id=config.GUILD_ID))
        self.member.guild = self.guild
        self.cog = NS(store=self.store, excluded=set())
        self.inter = NS(guild_id=config.GUILD_ID, guild=self.guild, user=self.member,
                        channel_id=500, client=NS(get_cog=lambda name: self.cog),
                        response=NS(defer=AsyncMock()), followup=NS(send=AsyncMock()))
        self.channels = {cid: NS(id=cid, name='normal', category=None, guild=self.guild,
                                permissions_for=MagicMock(return_value=discord.Permissions(
                                    view_channel=True, read_message_history=True)))
                         for cid in (100, 200, 500)}
        self.access = AsyncMock(side_effect=self.allow)
        self.patches = [patch.object(recap, 'fresh_access', self.access),
                        patch.object(recap.time, 'time', return_value=NOW)]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    async def allow(self, guild, owner, channel):
        self.assertEqual((guild.id, owner), (config.GUILD_ID, self.member.id))
        return self.member, self.channels[channel]

    def body(self):
        return self.inter.followup.send.call_args.args[0]

    async def test_real_entry_private_personal_no_mentions_no_analytics_and_no_write(self):
        before = self.path.read_bytes()
        await recap.open_weekly_recap(self.inter)
        self.assertIn('**1 天 · 1 個不同語音場次**', self.body())
        self.assertEqual(self.path.read_bytes(), before)
        self.inter.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        kw = self.inter.followup.send.call_args.kwargs
        self.assertTrue(kw['ephemeral'])
        self.assertEqual(kw['allowed_mentions'].to_dict(), {'parse': []})
        self.assertEqual(self.inter.followup.send.await_count, 1)
        self.assertNotIn('再參與率', self.body())
        self.assertNotIn('member-private-session', self.body())
        self.assertNotIn('120 秒共同參與已達標', self.body())
        self.assertIn('已核實公開開局 **1 場**', self.body())
        self.assertIn('非全會總數', self.body())
        highlights = self.body().split('**上週重點**\n')[1].split('\n')[0]
        self.assertEqual(highlights, '已核實公開開局 **1 場** · 你的到場觀測 **1 天**')
        self.assertLess(self.body().index(highlights), self.body().index('**上週公開場次**'))

    async def test_wrong_guild_and_unverified_owner_never_query(self):
        with patch.object(recap, 'own_week') as query:
            self.inter.guild_id = 9
            await recap.open_weekly_recap(self.inter)
            query.assert_not_called()
            self.inter.guild_id = config.GUILD_ID
            self.member.roles = []
            await recap.open_weekly_recap(self.inter)
            query.assert_not_called()
            self.assertIn('本人已驗證', self.body())

    async def test_revoked_source_and_test_labels_never_reveal_session_count(self):
        for blocked in (100, 200):
            async def deny(guild, owner, cid):
                if cid == blocked:
                    raise SourceUnavailable()
                return await self.allow(guild, owner, cid)
            self.access.side_effect = deny
            await recap.open_weekly_recap(self.inter)
            self.assertNotIn('1 個不同', self.body())
            self.assertIn('沒有可顯示', self.body())
        self.access.side_effect = self.allow
        self.channels[200].name = 'private sandbox'
        await recap.open_weekly_recap(self.inter)
        self.assertNotIn('1 個不同', self.body())

    async def test_source_and_member_revocation_before_send_is_respected(self):
        calls = 0
        async def revoke_source(guild, owner, cid):
            nonlocal calls
            calls += 1
            if calls == 3:  # Fresh voice-source check before sending.
                raise SourceUnavailable()
            return await self.allow(guild, owner, cid)
        self.access.side_effect = revoke_source
        await recap.open_weekly_recap(self.inter)
        self.assertIn('沒有可顯示', self.body())
        self.assertNotIn('**上週重點**', self.body())
        self.access.side_effect = self.allow
        with patch.object(recap, '_eligible', AsyncMock(side_effect=[self.member, SourceUnavailable()])):
            await recap.open_weekly_recap(self.inter)
        self.assertIn('權限已改變', self.body())
        self.assertNotIn('1 個不同', self.body())

    async def test_unavailable_database_or_cog_does_not_fabricate_zero(self):
        self.inter.client.get_cog = lambda name: None
        await recap.open_weekly_recap(self.inter)
        self.assertIn('缺漏未當作零', self.body())
        self.inter.client.get_cog = lambda name: self.cog
        with patch.object(recap, 'own_week', side_effect=sqlite3.OperationalError('offline')):
            await recap.open_weekly_recap(self.inter)
        self.assertIn('缺漏未當作零', self.body())
        self.assertNotIn('0 天', self.body())
        with patch.object(recap, '_visible', AsyncMock(side_effect=TimeoutError())):
            await recap.open_weekly_recap(self.inter)
        self.assertIn('缺漏未當作零', self.body())

    async def test_exclusions_and_language_preferences_use_fresh_member(self):
        self.cog.excluded = {200}
        await recap.open_weekly_recap(self.inter)
        self.assertIn('沒有可顯示', self.body())
        self.cog.excluded = set()
        self.member.roles.append(NS(id=7, name='語境偏好｜香港', managed=False,
                                    permissions=NS(value=0)))
        await recap.open_weekly_recap(self.inter)
        self.assertIn('上個完整星期嘅', self.body())

    async def test_public_fragment_requires_everyone_view_and_history_on_both_sources(self):
        for channel_id in (100, 200):
            for permission in ('view_channel', 'read_message_history'):
                allowed = discord.Permissions(view_channel=True, read_message_history=True)
                setattr(allowed, permission, False)
                self.channels[channel_id].permissions_for.return_value = allowed
                await recap.open_weekly_recap(self.inter)
                self.assertIn('**1 天 · 1 個不同語音場次**', self.body())
                self.assertIn('暫無可顯示的公開場次', self.body())
                self.assertNotIn('已核實公開開局 **1 場**', self.body())
            self.channels[channel_id].permissions_for.return_value = discord.Permissions(
                view_channel=True, read_message_history=True)

    async def test_public_access_revocation_never_leaves_a_public_fragment(self):
        calls = 0
        async def revoke_public(guild, owner, cid):
            nonlocal calls
            calls += 1
            if calls == 3:
                self.channels[200].permissions_for.return_value = discord.Permissions.none()
            return await self.allow(guild, owner, cid)
        self.access.side_effect = revoke_public
        await recap.open_weekly_recap(self.inter)
        self.assertIn('**1 天 · 1 個不同語音場次**', self.body())
        self.assertIn('暫無可顯示的公開場次', self.body())

    async def test_private_thread_is_never_a_public_memory_even_for_an_admin(self):
        thread = MagicMock(spec=discord.Thread)
        thread.id = 100
        thread.name = 'private'
        thread.category = None
        thread.guild = self.guild
        thread.is_private.return_value = True
        thread.permissions_for.return_value = discord.Permissions.all()
        self.channels[100] = thread
        await recap.open_weekly_recap(self.inter)
        self.assertIn('**1 天 · 1 個不同語音場次**', self.body())
        self.assertIn('暫無可顯示的公開場次', self.body())
        self.assertLess(len(self.body()), 2000)

    async def test_new_member_with_no_attendance_can_see_cross_member_public_week(self):
        self.member.id = 12
        await recap.open_weekly_recap(self.inter)
        self.assertIn('已核實公開開局 **1 場**', self.body())
        self.assertIn('沒有可顯示的到場觀測', self.body())
        self.assertLess(self.body().index('上週公開場次'), self.body().index('你的語音足跡'))
        self.assertNotIn('member-private-session', self.body())
        self.assertNotIn('再參與率', self.body())
        self.assertIn('30/11/2026', self.body())

    async def test_shared_rooms_fetched_once_for_all_members_sessions_and_both_parts(self):
        self.store.observe(config.GUILD_ID, 'different-session', None,
                           [NS(id=22, bot=False)],
                           source=dict(channel=100, voice=200, origin='natural'))
        await recap.open_weekly_recap(self.inter)
        self.assertIn('已核實公開開局 **2 場**', self.body())
        rooms = [call.args[2] for call in self.access.await_args_list]
        self.assertEqual(rooms.count(100), 1)
        self.assertEqual(rooms.count(200), 1)
        self.assertEqual(rooms.count(500), 2)  # Entry authorization and final membership gate.

    async def test_both_parts_share_one_frozen_hong_kong_week_window(self):
        with patch.object(recap, 'own_week', wraps=recap.own_week) as own, \
             patch.object(recap, 'public_week', wraps=recap.public_week) as public:
            await recap.open_weekly_recap(self.inter)
        self.assertEqual(own.call_args.args[3], public.call_args.args[2])

    async def test_public_limits_and_database_failure_leave_personal_recap_available(self):
        for status in ('limited', 'unavailable'):
            with patch.object(recap, 'public_week', return_value=dict(status=status, groups=[])):
                await recap.open_weekly_recap(self.inter)
            self.assertIn('上週總數未知', self.body())
            self.assertIn('**1 天 · 1 個不同語音場次**', self.body())
            highlights = self.body().split('**上週重點**\n')[1].split('\n')[0]
            self.assertEqual(highlights, '你的到場觀測 **1 天**')
            self.assertNotIn('**0', self.body())
        with patch.object(recap, 'public_week', side_effect=sqlite3.OperationalError('unavailable')):
            await recap.open_weekly_recap(self.inter)
        self.assertIn('上週總數未知', self.body())
        self.assertIn('**1 天 · 1 個不同語音場次**', self.body())
        with patch.object(recap, 'MAX_PUBLIC_CHANNELS', 1):
            await recap.open_weekly_recap(self.inter)
        self.assertIn('上週總數未知', self.body())
        self.assertIn('**1 天 · 1 個不同語音場次**', self.body())

    async def test_public_permission_timeout_leaves_personal_part_and_does_not_leak_partial_count(self):
        self.store.observe(config.GUILD_ID, 'other-room', None, [NS(id=22, bot=False)],
                           source=dict(channel=100, voice=300, origin='natural'))
        async def timeout_extra(guild, owner, cid):
            if cid == 300:
                raise TimeoutError()
            return await self.allow(guild, owner, cid)
        self.access.side_effect = timeout_extra
        await recap.open_weekly_recap(self.inter)
        self.assertIn('上週總數未知', self.body())
        self.assertIn('**1 天 · 1 個不同語音場次**', self.body())
        self.assertNotIn('已核實公開開局', self.body())

    def setup_keepsake_clicks(self, *, artwork=True):
        self.member.joined_at = datetime(2025, 12, 10, tzinfo=HK)
        self.inter.type = discord.InteractionType.component
        self.inter.message = NS(flags=NS(ephemeral=True))
        self.inter.app_permissions = discord.Permissions(embed_links=artwork, attach_files=artwork)
        self.inter.response.send_message = AsyncMock()

    async def click(self, label):
        view = self.inter.followup.send.call_args.kwargs['view']
        self.assertTrue(await view.interaction_check(self.inter))
        button = next(item for item in view.children if item.label == label)
        await button.callback(self.inter)
        kwargs = self.inter.followup.send.call_args.kwargs
        self.assertTrue(kwargs['ephemeral'])
        self.assertEqual(kwargs['allowed_mentions'].to_dict(), {'parse': []})
        return kwargs

    async def test_recap_collection_preview_and_reopen_preserve_privacy_with_artwork(self):
        self.setup_keepsake_clicks()
        self.store.observe(config.GUILD_ID, 'second-private-session', None,
                           [NS(id=10, bot=False), NS(id=11, bot=False)],
                           source=dict(channel=100, voice=200, origin='natural'))
        await recap.open_weekly_recap(self.inter)
        kwargs = self.inter.followup.send.call_args.kwargs
        self.assertEqual(kwargs['embed'].image.url, 'attachment://con9sole-harbour.jpg')
        await self.click('我的紀念票')
        for title in ('首次同行', '再次同隊', '入會週年'):
            self.assertIn(f'**{title}** · 已收藏', self.body())
        self.assertIn('語音同場', self.body())
        for label, style in (('首次同行', 'harbour'), ('再次同隊', 'arena'), ('入會週年', 'jade')):
            kwargs = await self.click(label)
            self.assertEqual(kwargs['embed'].image.url, f'attachment://con9sole-{style}.jpg')
            self.assertEqual(self.body().split('```')[1].strip(), f'在 Con9sole 留下一張{label}紀念票。')
            for private in ('2025', '2026', 'session', '餘額', 'EXP', '<@', '<#'):
                self.assertNotIn(private, self.body())
            await self.click('返回紀念票')

    async def test_art_permission_fallback_and_independent_anniversary(self):
        self.setup_keepsake_clicks(artwork=False)
        self.inter.client.get_cog = lambda name: None
        await recap.open_weekly_recap(self.inter)
        kwargs = await self.click('我的紀念票')
        self.assertIn('語音觀測範圍暫未能核實', self.body())
        self.assertIn('**入會週年** · 已收藏', self.body())
        self.assertNotIn('embed', kwargs)
        kwargs = await self.click('入會週年')
        self.assertIn('分享預覽', self.body())
        self.assertNotIn('file', kwargs)
        self.assertNotIn('embed', kwargs)

    async def test_forbidden_art_upload_can_fall_back_to_the_same_private_text(self):
        self.setup_keepsake_clicks()
        failure = discord.Forbidden(NS(status=403, reason='Forbidden'), {'code': 50013})
        self.inter.followup.send.side_effect = [failure, None]
        await recap.open_weekly_recap(self.inter)
        with_art, without_art = self.inter.followup.send.await_args_list
        self.assertIn('file', with_art.kwargs)
        self.assertNotIn('file', without_art.kwargs)
        self.assertEqual(with_art.args, without_art.args)
        self.assertIs(with_art.kwargs['view'], without_art.kwargs['view'])
        self.assertTrue(without_art.kwargs['ephemeral'])

    async def test_preview_rechecks_source_and_never_runs_from_other_users_or_shared_messages(self):
        self.setup_keepsake_clicks()
        await recap.open_weekly_recap(self.inter)
        await self.click('我的紀念票')
        view = self.inter.followup.send.call_args.kwargs['view']
        self.assertFalse(await view.interaction_check(NS(
            **{**vars(self.inter), 'user': NS(id=11, bot=False)})))
        self.inter.message.flags.ephemeral = False
        self.assertFalse(await view.interaction_check(self.inter))
        self.inter.message.flags.ephemeral = True
        self.assertEqual(self.inter.followup.send.await_count, 2)

        async def revoke_voice(guild, owner, cid):
            if cid == 200:
                raise SourceUnavailable()
            return await self.allow(guild, owner, cid)

        self.access.side_effect = revoke_voice
        await self.click('首次同行')
        self.assertIn('這張票目前無法核實', self.body())
        self.assertNotIn('在 Con9sole 留下', self.body())
        self.member.roles = []
        await self.click('入會週年')
        self.assertIn('會員或來源權限未能核實', self.body())
        self.assertNotIn('分享預覽', self.body())

    async def test_private_preview_uses_fresh_hong_kong_wording_but_neutral_share(self):
        self.setup_keepsake_clicks(artwork=False)
        self.member.roles.append(NS(id=7, name='語境偏好｜香港', managed=False,
                                    permissions=NS(value=0)))
        await recap.open_weekly_recap(self.inter)
        await self.click('我的紀念票')
        self.assertIn('撳已收藏嘅票', self.body())
        await self.click('入會週年')
        self.assertIn('助手唔會代你發送', self.body())
        self.assertEqual(self.body().split('```')[1].strip(), '在 Con9sole 留下一張入會週年紀念票。')


class PublicEvidenceTests(unittest.TestCase):
    setUp = WeeklyEvidenceTests.setUp
    see = WeeklyEvidenceTests.see

    def query(self, **kw):
        return recap.public_week(self.path, config.GUILD_ID, NOW, **kw)

    def test_session_counts_cross_members_once_and_only_in_first_observed_complete_week(self):
        self.see('shared', START, uid=11)
        self.see('shared', START + 5, uid=12)
        self.see('second', END - 1, uid=13)
        self.see('old-session', START - 1, uid=14)
        self.see('old-session', START + 1, uid=14)
        self.see('current', END, uid=15)
        self.see('other-guild', START, uid=16, guild=999)
        before = self.path.read_bytes()
        result = self.query()
        self.assertEqual(result, dict(status='ok', groups=[(100, 200, 2)]))
        self.assertEqual(before, self.path.read_bytes())
        self.assertNotIn('shared', repr(result))
        self.assertNotIn('user', repr(result))

    def test_test_unknown_and_empty_attendance_do_not_become_opened_sessions(self):
        self.see('valid', START, uid=11)
        self.see('test', START, uid=12, test=True)
        self.see('unknown', START, uid=13, origin='unknown')
        self.store.observe(config.GUILD_ID, 'legacy', None, [NS(id=14, bot=False)])
        self.store.observe(config.GUILD_ID, 'only-bot', None, [NS(id=99, bot=True)],
                           source=dict(channel=100, voice=200, origin='linked'))
        self.assertEqual(self.query()['groups'], [(100, 200, 1)])

    def test_both_test_channel_exclusions_apply_before_grouping(self):
        self.see('valid', START, uid=11)
        self.see('excluded-source', START, uid=12, source=300)
        self.see('excluded-voice', START, uid=13, voice=400)
        self.assertEqual(self.query(excluded_channels=(300, 400))['groups'], [(100, 200, 1)])

    def test_over_limit_rows_or_groups_are_unknown_without_partial_counts(self):
        self.see('first', START, uid=11)
        self.see('second', START + 1, uid=12, voice=300)
        for limit in ('MAX_PUBLIC_SESSIONS', 'MAX_PUBLIC_GROUPS'):
            with patch.object(recap, limit, 1):
                self.assertEqual(self.query(), dict(status='limited', groups=[]))

    def test_missing_database_is_not_created(self):
        path = Path(self.tmp.name) / 'missing'
        with self.assertRaises(sqlite3.Error):
            recap.public_week(path, config.GUILD_ID, NOW)
        self.assertFalse(path.exists())


if __name__ == '__main__':
    unittest.main()
