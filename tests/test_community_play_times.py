"""Synthetic evidence and the actual private admin-button callback."""
import tempfile
import math
import sqlite3
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import discord

from core.sqlite_storage import connect_sqlite
from features.community_outcomes import Outcomes
from features.community_play_times import report, render, HK


def ts(day, hour=12, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=HK).timestamp()


class PlayTimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/'synthetic.sqlite3'
        self.now = ts(1)
        self.store = Outcomes(self.path, clock=lambda: self.now)

    def observe(self, day, hour, session, people=(1,), *, guild=1, test=False, source=10, origin='natural'):
        self.now = ts(day, hour)
        self.store.observe(guild, session, None, [NS(id=u, bot=False) for u in people], test=test,
                           source=dict(channel=source, voice=source+1, origin=origin) if source else None)

    def result(self, **kwargs):
        return report(self.path, 1, ts(29), **kwargs)

    def test_hong_kong_half_open_complete_days_and_no_backfill(self):
        # Hong Kong midnight is the previous UTC date; today's data is excluded.
        self.observe(1, 0, 'start')
        self.observe(28, 23, 'last')
        self.observe(29, 0, 'today')
        self.now = ts(1,0)-1
        self.store.observe(1, 'before', None, [NS(id=2,bot=False)],
                           source=dict(channel=10,voice=11,origin='natural'))
        r = self.result()
        self.assertEqual((r['start'],r['end']), (ts(1,0),ts(29,0)))
        self.assertEqual((r['samples'],r['sessions']), (2,2))
        self.assertEqual(r['weekday_dates'], [4]*7)
        self.assertEqual(r['since'], ts(1))
        text = render(r)
        self.assertIn('不含今日',text)
        self.assertIn('星期一 23:00–24:00',text)
        self.assertEqual(report(self.path,1,ts(29,0))['samples'],r['samples'])

    def test_hong_kong_year_boundary(self):
        now = datetime(2027,1,1,0,0,tzinfo=HK).timestamp()
        r = report(self.path,1,now)
        self.assertEqual(r['start'],datetime(2026,12,4,0,0,tzinfo=HK).timestamp())
        self.assertEqual(r['end'],now)
        self.assertEqual(r['weekday_dates'],[4]*7)

    def test_union_rejoin_and_cross_session_person_date_hour_dedupe_and_daily_visits(self):
        self.observe(1, 20, 'a', (1,2))
        self.now += 60
        self.store.observe(1,'a',None,[NS(id=1,bot=False)],
                           source=dict(channel=10,voice=11,origin='natural'))
        self.observe(1, 20, 'b', (1,), origin='linked')
        self.observe(1, 21, 'c', (1,))
        # Same persisted session next day is present only in outcome_visits.
        self.observe(2, 20, 'a', (1,))
        self.observe(8, 20, 'd', (1,2))
        r = self.result()
        self.assertEqual((r['samples'],r['people'],r['sessions'],r['observed_days']), (6,2,4,3))
        first = r['slots'][0]
        self.assertEqual(first,dict(weekday=1,hour=20,samples=4,dates=2,people=2))
        self.assertEqual(r['suggestions'],[first])
        # Read-only repeat and store reopen have no effect on the result.
        self.store = Outcomes(self.path,clock=lambda:ts(29))
        self.assertEqual(r,self.result())

    def test_excludes_test_source_voice_guild_and_legacy_unknown(self):
        self.observe(1,20,'good')
        self.observe(1,20,'test',test=True)
        self.observe(1,20,'excluded-source',source=20)
        self.observe(1,20,'excluded-voice',source=30)
        self.observe(1,20,'other-guild',guild=2)
        self.observe(1,20,'legacy',source=None)
        self.observe(1,20,'bad-origin',origin='waiting')
        r = self.result(excluded_channels={20,31})
        self.assertEqual((r['samples'],r['excluded_rows'],r['unknown_rows']), (1,3,2))
        self.assertEqual(r['suggestions'],[])
        self.assertIn('資料不足',render(r))

    def test_multi_date_support_rank_cap_and_deterministic_order(self):
        for day in (1,8):
            for hour in (19,20,21,22):
                self.observe(day,hour,f'{day}-{hour}')
        # A huge one-off ranks in arrivals, but never earns a suggestion.
        self.observe(3,18,'one-off',tuple(range(100,150)))
        r = self.result()
        self.assertEqual(r['slots'][0]['samples'],50)
        self.assertEqual([s['hour'] for s in r['suggestions']],[19,20,21])
        self.assertTrue(all(s['dates']==2 for s in r['suggestions']))
        self.observe(15,22,'third-date')
        self.assertEqual(self.result()['suggestions'][0]['hour'],22)

    def test_coverage_is_guild_scoped_merged_clipped_and_gaps_unknown(self):
        self.now = ts(1,0)-5
        for offset in (0,5,10):
            self.now = ts(1,0)-5+offset
            self.store.heartbeat('a',success=True,guild=1)
        self.now = ts(1,0)
        self.store.heartbeat('overlap',success=True,guild=1)
        self.now += 10
        self.store.heartbeat('overlap',success=True,guild=1)
        self.now += 100
        self.store.heartbeat('overlap',success=True,guild=1)
        self.now += 5
        self.store.heartbeat('overlap',success=True,guild=1)
        self.store.heartbeat('foreign',success=True,guild=2)
        self.now += 5
        self.store.heartbeat('foreign',success=True,guild=2)
        r = self.result()
        self.assertEqual(r['coverage_seconds'],15)
        self.assertIn('抽樣漏接、重啟及停機未知',render(r))
        self.assertIn('沒有可用到場觀測',render(r))
        self.assertIn('唔代表冇活動',render(r,'hk'))
        self.assertEqual(r['suggestions'],[])

    def test_read_only_missing_corrupt_orphan_and_unknown_date_are_not_zero(self):
        missing = self.path.parent/'absent.sqlite3'
        with self.assertRaises(sqlite3.OperationalError):
            report(missing,1,ts(29))
        self.assertFalse(missing.exists())
        with connect_sqlite(self.path) as db:
            db.execute('INSERT INTO outcome_attendance VALUES(1,?,?,?)',('orphan',1,ts(1)))
            db.execute('INSERT INTO outcome_attendance VALUES(1,?,?,?)',('no-date',2,None))
            db.execute('INSERT INTO outcome_attendance VALUES(1,?,?,?)',('bad-date',3,'invalid'))
            before = list(db.iterdump())
        r = self.result()
        self.assertEqual((r['samples'],r['unknown_rows'],r['date_unknown']),(0,1,2))
        with connect_sqlite(self.path) as db:
            self.assertEqual(list(db.iterdump()),before)
            db.execute('DROP TABLE outcome_visits')
        with self.assertRaises(sqlite3.OperationalError):
            self.result()

    def test_real_infinities_in_both_sources_are_unknown_deduplicated_and_filtered(self):
        self.observe(1,20,'good')
        self.observe(1,20,'test',test=True)
        self.observe(1,20,'excluded',source=20)
        with connect_sqlite(self.path) as db:
            for table in ('outcome_attendance','outcome_visits'):
                for index, stamp in enumerate((math.inf,-math.inf)):
                    session = f'{table}-{index}'
                    if table == 'outcome_attendance':
                        db.execute('INSERT INTO outcome_attendance VALUES(?,?,?,?)',(1,session,99,stamp))
                    else:
                        db.execute('INSERT INTO outcome_visits VALUES(?,?,?,?,?)',(1,session,99,'unknown',stamp))
                # Identical non-finite event in both tables must count once.
                if table == 'outcome_attendance':
                    db.executemany('INSERT INTO outcome_attendance VALUES(?,?,?,?)',
                        [(1,'shared',99,math.inf),(1,'test',99,-math.inf),
                         (1,'excluded',99,math.inf),(2,'other-guild',99,math.inf)])
                else:
                    db.executemany('INSERT INTO outcome_visits VALUES(?,?,?,?,?)',
                        [(1,'shared',99,'unknown',math.inf),(1,'test',99,'unknown',-math.inf),
                         (1,'excluded',99,'unknown',math.inf),(2,'other-guild',99,'unknown',math.inf)])
            before = list(db.iterdump())
        r = self.result(excluded_channels={20})
        self.assertEqual((r['samples'],r['date_unknown'],r['unknown_rows']), (1,5,0))
        self.assertEqual(r['excluded_rows'],4)  # Two normal plus two deduplicated invalid.
        self.assertIn('全庫日期未知 5 筆無法分派期間',render(r))
        with connect_sqlite(self.path) as db:
            self.assertEqual(list(db.iterdump()),before)

    def test_normal_attendance_uses_time_range_index_without_schema_changes(self):
        from features.community_play_times import _EVENT_ROWS_SQL
        with connect_sqlite(self.path) as db:
            before = list(db.execute("SELECT name,sql FROM sqlite_master ORDER BY name"))
            rows = db.execute('EXPLAIN QUERY PLAN '+_EVENT_ROWS_SQL,
                              (1,ts(1,0),ts(29,0),1,ts(1,0),ts(29,0),
                               1,math.inf,-math.inf,1,math.inf,-math.inf)).fetchall()
            plan = '\n'.join(row[3] for row in rows)
        self.assertTrue(any('outcome_attendance' in row[3] and
                            'first_seen>?' in row[3] and 'first_seen<?' in row[3] for row in rows),plan)
        self.assertTrue(any('outcome_visits' in row[3] and 'guild=?' in row[3] for row in rows),plan)
        self.result()
        with connect_sqlite(self.path) as db:
            self.assertEqual(list(db.execute("SELECT name,sql FROM sqlite_master ORDER BY name")),before)

    def test_no_names_ids_or_pairing_and_render_bounded(self):
        for day in range(1,29):
            for hour in range(24):
                self.observe(day,hour,f'private-session-{day}-{hour}',(99999999,88888888))
        r = self.result()
        text = render(r)
        self.assertEqual((len(r['slots']),len(r['suggestions'])),(168,3))
        self.assertLess(len(text),1900)
        for hidden in ('99999999','88888888','private-session-'):
            self.assertNotIn(hidden,text)
        self.assertIn('不是完整在線時數、同時人數或完成遊戲',text)
        self.assertIn('沒有個人配對或自動通知',text)


class PrivatePlayTimeTests(unittest.IsolatedAsyncioTestCase):
    def context(self):
        from cogs.community_outcomes import CommunityOutcomes
        cog = object.__new__(CommunityOutcomes)
        cog.store = NS(path='synthetic-only')
        cog.excluded = {42}
        cog.authorized = AsyncMock(return_value=True)
        inter = NS(user=NS(id=1),guild_id=1,
                   response=NS(defer=AsyncMock(),send_message=AsyncMock()),
                   followup=NS(send=AsyncMock()))
        return CommunityOutcomes,cog,inter

    async def test_actual_menu_button_owner_guild_private_and_no_mentions(self):
        cls,cog,inter = self.context()
        await cls.menu_entry(cog,inter)
        view = inter.response.send_message.call_args.kwargs['view']
        button = next(b for b in view.children if b.label=='語音到場時段')
        for user,guild in ((2,1),(1,2)):
            other = NS(user=NS(id=user),guild_id=guild,response=NS(send_message=AsyncMock()))
            await button.callback(other)
            self.assertIn('自己的',other.response.send_message.call_args.args[0])
        with patch('features.community_play_times.report',return_value={}) as query, \
                patch('features.community_play_times.render',return_value='匿名統計'):
            await button.callback(inter)
        self.assertEqual(query.call_args.args[:2],('synthetic-only',1))
        self.assertEqual(query.call_args.kwargs,dict(excluded_channels={42}))
        self.assertTrue(inter.response.defer.call_args.kwargs['ephemeral'])
        self.assertEqual(inter.followup.send.call_args.args,('匿名統計',))
        self.assertTrue(inter.followup.send.call_args.kwargs['ephemeral'])
        self.assertEqual(inter.followup.send.call_args.kwargs['allowed_mentions'].to_dict(),
                         discord.AllowedMentions.none().to_dict())

    async def test_denial_revocation_chunk_recheck_and_query_failure(self):
        cls,cog,inter = self.context()
        # Same gate covers ordinary members, Helper and Tester.
        for role in ('member','Helper','Tester'):
            cog.authorized = AsyncMock(return_value=False)
            with patch('features.community_play_times.report') as query:
                await cls.play_times_report(cog,inter)
            query.assert_not_called()
            self.assertIn('管理員',inter.followup.send.call_args.args[0])
        cog.authorized = AsyncMock(side_effect=[True,False])
        with patch('features.community_play_times.report',return_value={}), \
                patch('features.community_play_times.render',return_value='PRIVATE'):
            await cls.play_times_report(cog,inter)
        self.assertIn('權限已改變',inter.followup.send.call_args.args[0])
        cog.authorized = AsyncMock(side_effect=[True,True,False])
        inter.followup.send.reset_mock()
        with patch('features.community_play_times.report',return_value={}), \
                patch('features.community_play_times.render',return_value=('a'*1000+'\n')*3):
            await cls.play_times_report(cog,inter)
        self.assertEqual(inter.followup.send.await_count,2)
        self.assertIn('權限已改變',inter.followup.send.call_args.args[0])
        self.assertTrue(all(len(call.args[0])<=1900 for call in inter.followup.send.call_args_list))
        cog.authorized = AsyncMock(return_value=True)
        with patch('features.community_play_times.report',side_effect=OSError('SECRET PATH')):
            await cls.play_times_report(cog,inter)
        self.assertIn('缺漏未當作零',inter.followup.send.call_args.args[0])
        self.assertNotIn('SECRET',inter.followup.send.call_args.args[0])

    async def test_fresh_real_member_roles_and_wrong_guild_at_new_entry(self):
        import config
        cls,cog,inter = self.context()
        del cog.authorized
        client = discord.Client(intents=discord.Intents.none())
        self.addAsyncCleanup(client.close)
        guild = discord.Guild(state=client._connection,data=dict(
            id=str(config.GUILD_ID),name='synthetic',owner_id='999',roles=[
                dict(id=str(config.GUILD_ID),name='@everyone',permissions='0'),
                dict(id='77',name='Admin',permissions=str(discord.Permissions(administrator=True).value))]))
        member = discord.Member(guild=guild,state=client._connection,data={
            'user':dict(id='10',username='fixture',discriminator='0',avatar=None),
            'roles':['77'],'joined_at':None,'flags':0})
        inter.guild= guild; inter.guild_id=guild.id; inter.user=member
        revoked = discord.Role(guild=guild,state=client._connection,
                              data=dict(id='77',name='Helper',permissions='0'))
        with patch.object(discord.Guild,'fetch_member',AsyncMock(return_value=member)), \
                patch.object(discord.Guild,'fetch_roles',AsyncMock(side_effect=[list(guild.roles),[guild.default_role,revoked]])), \
                patch('features.community_play_times.report',return_value={}), \
                patch('features.community_play_times.render',return_value='PRIVATE'):
            await cls.play_times_report(cog,inter)
        self.assertIn('權限已改變',inter.followup.send.call_args.args[0])
        inter.guild_id = guild.id+1
        with patch.object(discord.Guild,'fetch_member',AsyncMock()) as fetch, \
                patch('features.community_play_times.report') as query:
            await cls.play_times_report(cog,inter)
        fetch.assert_not_awaited(); query.assert_not_called()
