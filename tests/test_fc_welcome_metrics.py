"""Synthetic SQLite/interaction evidence only; no production accounts or writes."""
from datetime import datetime
import hashlib
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from core.sqlite_storage import connect_sqlite
from features.community_levels import Ledger
from features.community_outcomes import Outcomes
from features.fc_welcome_metrics import DAY, FC, FC_DESTINATION, observed_game, report, render
from features.observed_returns import HK
from features.referrals import Referrals


class TrialMetricsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.start = int(datetime(2026,12,25,23,30,tzinfo=HK).timestamp())
        self.now = self.start
        self.outcomes = Outcomes(self.root/'outcomes.sqlite3', clock=lambda: self.now)
        self.ledger = Ledger(self.root/'levels.sqlite3')
        self.referrals = Referrals(self.ledger)

    def join(self, user, delta=0, code=None, guild=1):
        self.referrals.joined(guild,user,self.start+delta,code)

    def see(self, user, sid, delta, *, game=FC, guild=1, source=10, voice=11, test=False, bot=False):
        self.now = self.start+delta
        self.outcomes.observe(guild,sid,None,[NS(id=user,bot=bot)],test=test,
                              source=dict(channel=source,voice=voice,origin='natural',game=game))

    def query(self, days=28, **kwargs):
        return report(self.outcomes.path,self.referrals.path,1,self.start,self.start+days*DAY,**kwargs)

    def cover(self):
        with connect_sqlite(self.outcomes.path) as db:
            db.execute('INSERT INTO outcome_coverage VALUES(?,?,?,?)',
                       (1,'synthetic',self.start,self.start+28*DAY))

    def test_first_human_join_cohort_dedupe_rejoin_guild_and_exact_14d_boundary(self):
        self.join(1,code='verified-code')
        self.join(1,code='verified-code')  # Duplicate Gateway event does not replace fresh.
        self.join(1,DAY,code='later')       # Rejoin cannot add a second person.
        self.join(2,13*DAY)
        self.join(3,14*DAY)                # Acquisition end excluded.
        self.join(4,-1); self.join(4,DAY)   # Old member never becomes a newcomer.
        self.join(5,guild=2)
        self.join(6,2*DAY)
        result = self.query(excluded_users={6})
        self.assertEqual(result['newcomers'],2)
        self.assertEqual(result['sources'],dict(threads_campaign=0,other_verified_invite=1,unknown=1))
        self.assertEqual(result['first']['denominator'],2)
        self.assertEqual(result['repeat']['denominator'],0)
        self.assertIsNone(result['first']['rate'])

    def test_two_rolling_windows_mature_separately_and_followup_beyond_trial(self):
        self.cover()
        self.join(1,13*DAY,code='observed')
        self.see(1,'first',20*DAY-1)         # Just before join+7d accepted.
        self.see(1,'first',21*DAY)           # Same session re-entry never repeat.
        self.see(1,'another',27*DAY-2)       # Just before first+7d accepted.
        early = self.query(19)
        self.assertEqual((early['first']['denominator'],early['first']['pending']), (0,1))
        at_first = self.query(20)
        self.assertEqual((at_first['first']['numerator'],at_first['first']['denominator']), (1,1))
        self.assertEqual((at_first['repeat']['denominator'],at_first['repeat']['pending']), (0,1))
        final = self.query(28)
        self.assertEqual((final['repeat']['numerator'],final['repeat']['denominator']), (1,1))
        self.assertEqual(final['first']['rate'],1)
        self.assertEqual(final['repeat']['rate'],1)
        self.assertEqual(final['status'],'complete')
        self.assertEqual(self.query(40)['observed_through'],self.start+28*DAY)

    def test_immature_successes_do_not_inflate_mature_denominators(self):
        self.cover()
        self.join(1); self.join(2,6*DAY)
        self.see(1,'first',DAY)
        self.see(2,'second',6*DAY)
        self.see(2,'third',6*DAY+1)
        result = self.query(8)
        self.assertEqual((result['first']['numerator'],result['first']['denominator'],result['first']['pending_success']), (1,1,1))
        self.assertEqual((result['repeat']['numerator'],result['repeat']['denominator'],result['repeat']['pending_success']), (0,1,1))

    def test_late_first_session_bot_tests_other_game_and_unknown_sources(self):
        for user in range(1,7): self.join(user)
        self.see(1,'late',7*DAY+1)
        self.see(2,'bot',DAY,bot=True)
        self.see(3,'test',DAY,test=True)
        self.see(4,'apex',DAY,game='Apex Legends')
        self.see(5,'unknown',DAY,game=None)
        self.see(5,'fc',2*DAY)
        self.see(5,'fc-repeat',3*DAY)
        self.see(6,'excluded',DAY,source=50)
        result = self.query(excluded_channels={50})
        self.assertEqual(result['first']['numerator'],1)
        self.assertEqual(result['unknown_first_anchor'],1)
        self.assertEqual(result['repeat']['denominator'],0)
        self.assertEqual(result['unknown_attendance'],1)

    def test_restart_same_session_and_legacy_game_markers_never_backfill(self):
        self.join(1)
        self.see(1,'old',DAY,game=None)
        self.outcomes = Outcomes(self.outcomes.path,clock=lambda:self.now)
        self.see(1,'old',2*DAY)  # Today's game cannot explain yesterday's attendance.
        self.see(1,'fc',3*DAY)
        self.see(1,'fc',4*DAY)
        result = self.query()
        self.assertEqual(result['first']['numerator'],1)
        self.assertEqual(result['unknown_first_anchor'],1)
        self.assertEqual(result['repeat']['numerator'],0)

    def test_changed_game_invalidates_whole_session_without_relabelling(self):
        self.join(1)
        self.see(1,'mixed',DAY)
        self.see(1,'mixed',2*DAY,game='Apex Legends')
        self.see(1,'mixed',3*DAY)
        self.assertEqual(self.query()['first']['numerator'],0)

    def test_coverage_gaps_keep_observed_lower_bound_and_unknown_rate(self):
        self.join(1); self.see(1,'fc',DAY); self.see(1,'fc-again',2*DAY)
        result = self.query()
        self.assertEqual(result['first']['numerator'],1)
        self.assertEqual(result['unknown_first_anchor'],1)
        self.assertEqual(result['repeat']['numerator'],0)
        self.assertEqual(result['repeat']['denominator'],0)
        self.assertEqual(result['repeat']['covered'],0)
        self.assertIsNone(result['repeat']['rate'])
        self.cover()
        self.assertEqual(self.query()['repeat']['rate'],1)

    def test_gap_before_first_excludes_anchor_even_when_full_repeat_window_covered(self):
        self.join(1)
        self.see(1,'first-observed',DAY)
        self.see(1,'another-observed',2*DAY)
        with connect_sqlite(self.outcomes.path) as db:
            db.execute('INSERT INTO outcome_coverage VALUES(?,?,?,?)',
                       (1,'only_after_first',self.start+DAY,self.start+8*DAY))
        result = self.query()
        self.assertEqual(result['first']['numerator'],1)
        self.assertEqual(result['unknown_first_anchor'],1)
        self.assertEqual(result['repeat']['denominator'],0)
        self.assertEqual(result['repeat']['numerator'],0)
        self.assertIsNone(result['repeat']['rate'])
        self.assertIn('首次觀測前的覆蓋缺口',render(result))
        # Continuity before the first observation must also be evidenced.
        self.cover()
        trusted = self.query()
        self.assertEqual(trusted['unknown_first_anchor'],0)
        self.assertEqual(trusted['repeat']['denominator'],1)
        self.assertEqual(trusted['repeat']['rate'],1)

    def test_off_future_missing_sources_and_read_only_no_rewards(self):
        missing = self.root/'missing.sqlite3'
        self.assertEqual(report(missing,missing,1,0,self.start),dict(status='off'))
        self.assertEqual(report(missing,missing,1,self.start,self.start-1)['status'],'scheduled')
        with self.assertRaises(Exception): report(missing,missing,1,self.start,self.start)
        self.assertFalse(missing.exists())
        self.join(1); self.see(1,'fc',DAY)
        paths = (self.outcomes.path,self.referrals.path)
        before = [hashlib.sha256(path.read_bytes()).hexdigest() for path in paths]
        output = render(self.query())
        self.assertEqual(before,[hashlib.sha256(path.read_bytes()).hexdigest() for path in paths])
        self.assertIn('2026-12-25 23:30:00',output)
        self.assertIn('2027-01-08 23:30:00',output)
        self.assertIn('2027-01-22 23:30:00',output)
        self.assertNotIn('verified-code',output)
        self.assertNotIn('<@',output)
        self.assertNotIn("'user':",str(self.query()))
        self.assertNotIn("'session':",str(self.query()))
        self.assertEqual(self.ledger.profile(1,1)['total'],0)
        for start in (-1,True,float('nan')):
            with self.assertRaises(ValueError): report(missing,missing,1,start,self.start)

    def test_exact_route_or_recorded_plan_never_channel_name_inference(self):
        channel = NS(category_id=20,name='FC')
        cards = NS(state=dict(settings=dict(routes={'20':FC_DESTINATION})))
        self.assertEqual(observed_game(None,dict(destination=FC_DESTINATION),channel,cards),FC)
        self.assertIsNone(observed_game(None,dict(destination=12),channel,cards))
        self.assertIsNone(observed_game(None,dict(destination=FC_DESTINATION,game='Apex'),channel,cards))
        self.assertIsNone(observed_game(None,dict(destination=FC_DESTINATION),channel,NS(state={})))
        self.assertEqual(observed_game(dict(game=FC),{},channel,cards),FC)

    def test_only_exact_verified_campaign_codes_are_threads_no_discovery_inference(self):
        for user,code in enumerate(('mpWqwsJMX3','S5nSjRzX9M','threads-invitation','other',None),1):
            self.join(user,code=code)
        result = self.query()
        self.assertEqual(result['sources'],dict(threads_campaign=2,other_verified_invite=2,unknown=1))
        output = render(result)
        self.assertIn('Discovery 來源未能核實',output)
        self.assertIn('轉貼可污染來源',output)
        self.assertNotIn('mpWqwsJMX3',output)
        self.referrals.save_link(1,99,'mpWqwsJMX3')  # Personal links never use campaign classification.
        self.assertEqual(self.query()['sources'],dict(threads_campaign=1,other_verified_invite=3,unknown=1))

    def test_7_day_right_boundaries_do_not_enter_first_or_return_numerators(self):
        self.join(1); self.join(2)
        self.see(1,'late-first',7*DAY)
        self.see(2,'first',DAY)
        self.see(2,'late-repeat',8*DAY)
        result = self.query()
        self.assertEqual(result['first']['numerator'],1)
        self.assertEqual(result['repeat']['numerator'],0)


class PrivateTrialTests(unittest.IsolatedAsyncioTestCase):
    def interaction(self):
        return NS(guild_id=1,guild=NS(),user=NS(id=1,roles=[]),response=NS(defer=AsyncMock(),send_message=AsyncMock()),
                  followup=NS(send=AsyncMock()))

    async def test_menu_entry_point_private_no_mentions_and_repeat_fresh_admin_check(self):
        from cogs.community_outcomes import CommunityOutcomes
        cog = object.__new__(CommunityOutcomes)
        cog.authorized = AsyncMock(return_value=True)
        cog.bot = NS(get_cog=lambda _: None)
        cog.store = NS(path=None); cog.excluded = set()
        inter = self.interaction()
        with patch('cogs.community_outcomes.config.FC_WELCOME_PILOT_START',0,create=True):
            await cog.menu_entry(inter)
            view = inter.response.send_message.call_args.kwargs['view']
            button = next(child for child in view.children if child.label == 'FC 新人試行 (Beta)')
            await button.callback(inter)
        self.assertTrue(inter.response.defer.call_args.kwargs['ephemeral'])
        self.assertTrue(inter.followup.send.call_args.kwargs['ephemeral'])
        self.assertEqual(inter.followup.send.call_args.kwargs['allowed_mentions'].to_dict(), {'parse':[]})
        self.assertIn('未設定',inter.followup.send.call_args.args[0])
        self.assertGreaterEqual(cog.authorized.await_count,4)

    async def test_denied_or_revoked_authority_never_discloses_results(self):
        from cogs.community_outcomes import CommunityOutcomes
        cog = object.__new__(CommunityOutcomes)
        cog.bot = NS(get_cog=lambda _: None); cog.store = NS(path=None); cog.excluded = set()
        for checks in ([False],[True,False]):
            inter = self.interaction(); cog.authorized = AsyncMock(side_effect=checks)
            with patch('cogs.community_outcomes.config.FC_WELCOME_PILOT_START',0,create=True):
                await cog.fc_trial_report(inter)
            self.assertNotIn('未設定',inter.followup.send.call_args.args[0])
            self.assertTrue(inter.followup.send.call_args.kwargs['ephemeral'])

    async def test_active_missing_source_unknown_not_zero(self):
        from cogs.community_outcomes import CommunityOutcomes
        cog = object.__new__(CommunityOutcomes)
        cog.authorized = AsyncMock(return_value=True)
        cog.bot = NS(get_cog=lambda _: None); cog.store = NS(path=None); cog.excluded = set()
        inter = self.interaction()
        with patch('cogs.community_outcomes.config.FC_WELCOME_PILOT_START',1,create=True):
            await cog.fc_trial_report(inter)
        self.assertIn('缺漏未當作零',inter.followup.send.call_args.args[0])

    async def test_real_sampler_to_private_active_report_without_backfill(self):
        from cogs.community_outcomes import CommunityOutcomes
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            start = int(datetime(2026,12,1,tzinfo=HK).timestamp())
            store = Outcomes(root/'outcomes.sqlite3',clock=lambda:start+DAY)
            referrals = Referrals(Ledger(root/'levels.sqlite3'))
            referrals.joined(1,1,start,'private-observed-code')
            session = dict(id='fc',message=100,destination=FC_DESTINATION)
            cards = NS(state=dict(sessions={'11':session},settings=dict(routes={'20':FC_DESTINATION})))
            plans = NS(book=NS(get=lambda _: None))
            channel = NS(id=11,category_id=20,name='not a game label',category=None,
                         members=[NS(id=1,bot=False),NS(id=99,bot=True)])
            guild = NS(id=1,afk_channel=None,voice_channels=[channel],get_channel=lambda _:channel)
            cogs = {'SquadCards':cards,'SquadPlans':plans,'Invites':NS(store=referrals)}
            cog = object.__new__(CommunityOutcomes)
            cog.bot = NS(is_ready=lambda:True,get_guild=lambda _:guild,get_cog=cogs.get)
            cog.store = store; cog.excluded = set(); cog.authorized = AsyncMock(return_value=True)
            from features.co_participation import CoParticipation
            cog.coplay = CoParticipation()
            with patch('cogs.community_outcomes.config.GUILD_ID',1), patch('cogs.community_outcomes.time.time',return_value=start+DAY):
                with patch('cogs.community_outcomes.config.FC_WELCOME_PILOT_START',0,create=True):
                    session['id'] = 'before-enabled'
                    await cog._observe()
                with patch('cogs.community_outcomes.config.FC_WELCOME_PILOT_START',start,create=True):
                    await cog._observe()  # The existing session remains unknown.
                    session['id'] = 'new-fc'
                    await cog._observe()
                    # Finishing the trial must not erase an unchanged route-only label.
                    with patch('cogs.community_outcomes.time.time', return_value=start+28*DAY+5):
                        await cog._observe()
            with connect_sqlite(store.path) as db:
                self.assertEqual(db.execute('SELECT recorded_game FROM outcome_sessions ORDER BY session').fetchall(),
                                 [(None,),(FC,)])
                self.assertEqual(db.execute('SELECT COUNT(*) FROM outcome_attendance').fetchone()[0],2)
            inter = self.interaction()
            with patch('cogs.community_outcomes.config.FC_WELCOME_PILOT_START',start,create=True), patch('cogs.community_outcomes.time.time',return_value=start+28*DAY):
                await cog.fc_trial_report(inter)
            output = '\n'.join(call.args[0] for call in inter.followup.send.call_args_list)
            self.assertIn('已觀測 1／成熟分母 1',output)
            self.assertNotIn('private-observed-code',output)
            self.assertTrue(all(call.kwargs['ephemeral'] for call in inter.followup.send.call_args_list))
            self.assertTrue(all(len(call.args[0]) <= 1900 for call in inter.followup.send.call_args_list))


if __name__ == '__main__':
    unittest.main()
