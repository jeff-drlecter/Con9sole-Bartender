"""Synthetic tests for private, read-only dashboard cohorts."""
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from core.sqlite_storage import connect_sqlite
from features.community_dashboard import report, render
from features.community_levels import Ledger
from features.community_outcomes import Outcomes
from features.fc_welcome_metrics import DAY
from features.growth_baseline import MemberSnapshot
from features.observed_returns import HK
from features.referrals import Referrals


class DashboardEvidence:
    def __init__(self, root):
        self.end = datetime(2026, 12, 17, tzinfo=HK).timestamp()
        self.start = self.end - 7 * DAY
        self.as_of = self.end + 9 * 3600
        self.clock = self.start - DAY
        self.outcomes = Outcomes(root / 'outcomes.sqlite3', clock=lambda: self.clock)
        self.referrals = Referrals(Ledger(root / 'levels.sqlite3'))
        self.roster = MemberSnapshot(frozenset({62101, 62102, 62103, 62104}), frozenset({62103}),
                                     dict(enumeration_complete=True, snapshot_finished_at=self.as_of))

    def cover(self, start, end, guild=1):
        with connect_sqlite(self.outcomes.path) as db:
            db.execute('INSERT INTO outcome_coverage VALUES(?,?,?,?)', (guild, 'fixture', start, end))

    def visit(self, name, stamp, people, *, game=None, plan=None, test=False, source=20, guild=1, bot=False):
        self.clock = stamp
        evidence = (dict(channel=source, voice=30, origin='linked' if plan else 'natural', game=game)
                    if source else None)
        self.outcomes.observe(guild, name, plan, [NS(id=uid, bot=bot) for uid in people],
                              test=test, source=evidence)

    def query(self, *, membership=True, excluded_channels=(), referrals=True):
        return report(self.outcomes.path, self.referrals.path if referrals else None, 1, self.as_of,
                      self.roster if membership else None, excluded_channels=excluded_channels)


class DashboardTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = DashboardEvidence(Path(tmp.name))

    def test_hong_kong_week_activity_and_game_ranking_respect_scope(self):
        d = self.data
        d.cover(d.start, d.as_of)
        d.visit('old-session', d.start - 1, [62101], game='NBA 2K')
        d.visit('old-session', d.start, [62101, 999980], game='NBA 2K')  # In-range daily visit.
        d.visit('old-session', d.start + DAY, [62101, 999980], game='NBA 2K')
        d.visit('another-session', d.start, [62101], game='NBA 2K27')
        d.visit('test-session', d.start, [62104], game='GTA', test=True)
        d.visit('bot-session', d.start, [62103], game='GTA', bot=True)
        d.visit('excluded-session', d.start, [62104], game='GTA', source=999)
        d.visit('guild-session', d.start, [62104], game='GTA', guild=2)
        d.visit('end-session', d.end, [62104], game='GTA')
        d.visit('gta-session', d.end - 1, [62102], game='GTA')
        d.visit('private-session', d.end - 1, [62101], game='private arbitrary text')
        r = d.query(excluded_channels={999})
        self.assertEqual((r['start'], r['end']), (d.start, d.end))
        self.assertEqual(r['coverage'], 7 * DAY)
        self.assertEqual(r['activity'], dict(numerator=2, denominator=3, rate=2/3, observed=3, snapshot=d.as_of))
        self.assertEqual(r['popularity']['games'], [
            dict(game='NBA 2K', accounts=2, sessions=2), dict(game='GTA', accounts=1, sessions=1)])
        self.assertEqual(r['popularity']['sessions'], 4)
        self.assertEqual(r['popularity']['unknown_game_sessions'], 1)
        self.assertIn('2026-12-10 00:00', render(r))
        for value in ('private arbitrary text', 'private-session', '62101', '999980', '<@'):
            self.assertNotIn(value, render(r) + str(r))

    def test_group_rate_uses_existing_coplay_deduplicates_plans_and_waits_for_maturity(self):
        d = self.data
        d.cover(d.start, d.as_of)
        d.visit('first', d.start, [62101, 62102], plan='private-plan')
        d.outcomes.mark_coplay(1, 'first', 30, d.start + 120)
        d.visit('same-plan', d.start + DAY, [62101, 62102], plan='private-plan')
        d.outcomes.mark_coplay(1, 'same-plan', 30, d.start + DAY + 120)
        d.visit('separate', d.start, [62101], plan='other-plan')
        d.visit('separate', d.start + 120, [62102], plan='other-plan')  # Sequential attendance.
        d.visit('late-proof', d.start, [62101, 62102], plan='expiry-boundary')
        d.outcomes.mark_coplay(1, 'late-proof', 30, d.start + DAY)  # Exclusive end.
        d.visit('natural', d.start, [62101, 62102])
        d.outcomes.mark_coplay(1, 'natural', 30, d.start + 120)
        d.visit('false-voice', d.start, [62101, 62102], plan='voice-mismatch')
        d.outcomes.mark_coplay(1, 'false-voice', 999, d.start + 120)
        d.visit('new', d.end - 1, [62101], plan='new-plan')
        d.visit('test', d.start, [62101, 62102], plan='test-plan', test=True)
        d.visit('test-sibling', d.start, [62101, 62102], plan='test-plan')
        d.outcomes.mark_coplay(1, 'test-sibling', 30, d.start + 120)
        d.visit('excluded', d.start, [62101, 62102], plan='excluded-plan', source=999)
        d.outcomes.mark_coplay(1, 'excluded', 30, d.start + 120)
        r = d.query(excluded_channels={999})['groups']
        self.assertEqual((r['qualified'], r['mature'], r['pending'], r['unknown'], r['rate']), (1, 4, 1, 0, .25))
        self.assertNotIn('private-plan', str(r))

    def test_unknown_coverage_membership_and_sources_preserve_observed_samples(self):
        d = self.data
        d.cover(d.start, d.start + 120)
        d.cover(d.start, d.as_of, guild=2)
        d.visit('paired', d.start, [62101, 62102], plan='plan')
        d.outcomes.mark_coplay(1, 'paired', 30, d.start + 120)
        d.visit('unresolved', d.start, [62101], plan='unresolved-plan')
        d.visit('legacy', d.start, [62104], source=None)
        with connect_sqlite(d.outcomes.path) as db:
            db.execute("UPDATE outcome_attendance SET first_seen=NULL WHERE session='legacy'")
        r = d.query(membership=False, referrals=False)
        self.assertEqual(r['coverage'], 120)
        self.assertEqual(r['activity']['observed'], 2)
        self.assertIsNone(r['activity']['denominator'])
        self.assertIsNone(r['activity']['rate'])
        self.assertIsNone(r['retention'])
        self.assertEqual(r['popularity']['unknown_arrival_date'], 1)
        self.assertEqual(r['popularity']['unknown_arrival_source'], 1)
        self.assertEqual((r['groups']['qualified'], r['groups']['unknown']), (1, 1))
        self.assertIsNone(r['groups']['rate'])
        self.assertIn('比率未知', render(r))

    def test_retention_reuses_newcomer_cohort_and_skips_immature_windows(self):
        d = self.data
        d.cover(d.start - DAY, d.as_of)
        d.referrals.joined(1, 62101, d.start - DAY, None)
        d.referrals.joined(1, 62102, d.end - 2 * DAY, None)
        d.referrals.joined(1, 62104, d.start - DAY - 1, None)
        d.visit('first', d.start, [62101])
        d.visit('first', d.start + DAY, [62101])  # Same-session revisit never counts.
        d.visit('again', d.start + 2 * DAY, [62101])
        d.visit('not-mature', d.end - DAY, [62102])
        d.visit('anchor-unknown', d.start, [62104])
        r = d.query()['retention']
        self.assertEqual(r['joins'], 3)
        self.assertEqual(r['unknown_anchor'], 1)
        self.assertEqual(r['repeat'], dict(numerator=1, denominator=1, pending=1, pending_success=0, covered=1))
        self.assertIn('7×24 小時內到另一場 1／1', render(d.query()))


class PrivateDashboardTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_admin_menu_and_fresh_permission_check(self):
        from cogs.community_outcomes import CommunityOutcomes

        def interaction(uid):
            return NS(guild_id=1, guild=NS(), user=NS(id=uid, roles=[]),
                      response=NS(defer=AsyncMock(), send_message=AsyncMock()), followup=NS(send=AsyncMock()))

        with TemporaryDirectory() as tmp:
            d = DashboardEvidence(Path(tmp))
            cog = object.__new__(CommunityOutcomes)
            cog.bot = NS(get_cog=lambda _: NS(store=d.referrals))
            cog.store = d.outcomes
            cog.excluded = set()
            cog.authorized = AsyncMock(return_value=True)
            owner = interaction(1)
            other = interaction(2)
            await cog.menu_entry(owner)
            preview = owner.response.send_message.call_args.kwargs
            self.assertTrue(preview['ephemeral'])
            button = next(b for b in preview['view'].children if b.label == '社群儀表板')

            with (patch('features.growth_baseline.enumerate_members', new=AsyncMock(return_value=d.roster)) as read,
                  patch('cogs.community_outcomes.time.time', return_value=d.as_of)):
                await button.callback(other)
                self.assertTrue(other.response.send_message.call_args.kwargs['ephemeral'])
                read.assert_not_awaited()
                cog.authorized = AsyncMock(return_value=False)
                await button.callback(owner)
                read.assert_not_awaited()
                self.assertIn('只限本伺服器管理員', owner.followup.send.call_args.args[0])
                cog.authorized = AsyncMock(side_effect=[True, False])
                await button.callback(owner)
                self.assertIn('權限已改變', owner.followup.send.call_args.args[0])
                cog.authorized = AsyncMock(return_value=True)
                await button.callback(owner)
                sent = owner.followup.send.call_args
                self.assertIn('觀測活躍率', sent.args[0])
                self.assertLess(len(sent.args[0].encode('utf-16-le')) // 2, 2000)
                self.assertTrue(owner.response.defer.call_args.kwargs['ephemeral'])
                self.assertTrue(sent.kwargs['ephemeral'])
                self.assertEqual(sent.kwargs['allowed_mentions'].to_dict(), {'parse': []})
