"""Synthetic read-only retention and private Admin entry-point checks."""
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from core.sqlite_storage import connect_sqlite
from features.club_growth import report, render
from features.community_levels import Ledger
from features.community_outcomes import Outcomes
from features.fc_welcome_metrics import DAY
from features.observed_returns import HK
from features.referrals import Referrals


class GrowthEvidence:
    def __init__(self, root):
        self.cutoff = datetime(2026, 12, 28, 9, tzinfo=HK).timestamp()
        self.start = datetime(2026, 12, 1, tzinfo=HK).timestamp()
        self.clock = self.start
        self.outcomes = Outcomes(root/'outcomes.sqlite3', clock=lambda: self.clock)
        self.ledger = Ledger(root/'levels.sqlite3')
        self.invites = Referrals(self.ledger)

    def join(self, user, offset=0, code=None, guild=1):
        self.invites.joined(guild, user, self.start+offset, code)

    def arrive(self, user, session, offset, *, game=None, test=False, bot=False, source=101, guild=1):
        self.clock = self.start+offset
        self.outcomes.observe(guild, session, None, [NS(id=user, bot=bot)], test=test,
                              source=dict(channel=source, voice=102, origin='natural', game=game) if source else None)

    def cover(self, offset=0, *, until=None):
        with connect_sqlite(self.outcomes.path) as db:
            db.execute('INSERT INTO outcome_coverage VALUES(?, ?, ?, ?)',
                       (1, 'synthetic-coverage', self.start+offset,
                        self.cutoff if until is None else self.start+until))

    def query(self, **kwargs):
        return report(self.outcomes.path, self.invites.path, 1, self.cutoff, **kwargs)


class GrowthReportTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = GrowthEvidence(Path(temp.name))

    def test_existing_sources_distinct_sessions_dedupe_and_game_switches(self):
        d = self.data
        d.cover()
        d.join(1, code='mpWqwsJMX3')
        d.join(1, code='mpWqwsJMX3')
        d.join(1, DAY, 'rejoin-must-not-reattribute')
        d.join(2, code='S5nSjRzX9M')
        d.invites.save_link(1, 100, 'S5nSjRzX9M')
        d.join(3)
        d.join(4, code='threads-looking-unverified-link')
        d.join(5, guild=2)
        d.join(6, -1)
        d.join(6, DAY)
        d.join(7, d.cutoff-d.start)  # Exclusive cohort end.
        d.join(8, -1)  # Before Hong Kong midnight, regardless of UTC date.
        d.join(9)
        d.arrive(1, 'first', DAY, game='EA SPORTS FC')
        d.arrive(1, 'first', 2*DAY, game='EA SPORTS FC')
        d.arrive(1, 'second', 3*DAY, game='Apex Legends')
        d.arrive(2, 'first-2', DAY, game='NBA 2K')
        d.arrive(2, 'second-2', 2*DAY, game='NBA 2K27')
        d.arrive(3, 'first-3', DAY)  # A confirmed arrival with unknown game.
        d.arrive(3, 'second-3', 2*DAY, game='EA SPORTS FC')
        d.arrive(4, 'test-4', DAY, test=True)
        d.arrive(4, 'excluded-4', DAY, source=999)
        d.arrive(4, 'bot-4', DAY, bot=True)
        d.arrive(4, 'other-guild', DAY, guild=2)
        before = [path.read_bytes() for path in (d.outcomes.path, d.invites.path)]
        result = d.query(excluded_channels={999}, excluded_users={9})
        self.assertEqual(before, [path.read_bytes() for path in (d.outcomes.path, d.invites.path)])
        self.assertEqual(d.ledger.profile(1, 1)['total'], 0)
        groups = result['groups']
        self.assertEqual([g['joins'] for g in groups.values()], [4, 1, 2, 1])
        self.assertEqual([g['first_72h']['numerator'] for g in groups.values()], [3, 1, 1, 1])
        self.assertEqual(groups['all']['first'], dict(numerator=3, denominator=4, pending=0,
                                                      pending_success=0, covered=4))
        self.assertEqual(groups['all']['repeat']['numerator'], 3)
        self.assertEqual(groups['threads_campaign']['different_game'], 1)
        self.assertEqual(groups['other_verified_invite']['different_game'], 0)
        self.assertEqual(groups['unknown']['unknown_game'], 1)
        output = render(result)
        self.assertIn('2026-12-01 00:00:00', output)
        self.assertIn('50.0%', output)  # One activation across two known non-Threads joins.
        self.assertNotIn('mpWqwsJMX3', output)
        self.assertNotIn('rejoin-must-not-reattribute', str(result))
        self.assertNotIn('first-2', str(result))
        self.assertNotIn('<@', output)
        self.assertLess(len(output), 1900)

    def test_pending_coverage_and_unknown_anchor_do_not_become_failures(self):
        d = self.data
        d.cover(offset=1)
        d.join(1)
        d.arrive(1, 's1', DAY)
        d.arrive(1, 's2', 2*DAY)
        d.join(2, DAY)
        d.arrive(2, 'unknown-source', 2*DAY, source=None)
        d.arrive(2, 'after-unknown', 3*DAY)
        d.join(3, 23*DAY)
        d.arrive(3, 'pending', 24*DAY)
        d.join(4, DAY)
        d.arrive(4, 'outside-first', 8*DAY)
        d.join(5, DAY)
        d.arrive(5, 'anchor', 2*DAY)
        d.arrive(5, 'outside-repeat', 9*DAY)
        d.join(6, DAY)
        d.arrive(6, 'another-anchor', 2*DAY)
        d.arrive(6, 'reentry-not-repeat', 2*DAY)  # Duplicate receipt within same session.
        d.arrive(6, 'same-sampled-instant-not-repeat', 2*DAY)
        d.join(7, 19*DAY)
        d.arrive(7, 'later-first', 24*DAY)
        d.arrive(7, 'early-return', 25*DAY)
        summary = d.query()['groups']['all']
        self.assertEqual(summary['first'], dict(numerator=5, denominator=6, pending=1,
                                                pending_success=1, covered=4))
        self.assertEqual(summary['repeat'], dict(numerator=0, denominator=2, pending=2,
                                                 pending_success=1, covered=2))
        self.assertEqual(summary['unknown_anchor'], 2)
        self.assertEqual(summary['unknown_arrivals'], 1)
        self.assertIn('比率未知', render(d.query()))

    def test_72h_join_and_cutoff_boundaries_are_rolling_per_account(self):
        d = self.data
        cutoff = d.cutoff-d.start
        d.cover()
        d.join(1, 60, code='mpWqwsJMX3')
        d.arrive(1, 'before-join', 59)
        d.arrive(1, 'at-join', 60)
        d.arrive(1, 'at-join', 61)  # Re-sampling the same session is idempotent.
        d.arrive(1, 'another-session', 62)  # Only one success per account.
        d.join(2, 60, code='other-verified-link')
        d.arrive(2, 'other-before-join', 59)
        d.arrive(2, 'at-end', 3*DAY+60)
        d.join(3, cutoff-3*DAY)
        d.arrive(3, 'exact-cutoff', cutoff)  # At the exclusive end of a mature window.
        d.join(4, cutoff-3*DAY+1, code='mpWqwsJMX3')
        d.arrive(4, 'pending-success', cutoff)
        d.join(5, 60, code='other-verified-link')
        d.arrive(5, 'before-end', 3*DAY+59)
        d.join(6, 60)
        d.arrive(6, 'unknown-source', DAY, source=None)
        d.arrive(6, 'within-seven-days', 5*DAY)
        d.join(7, cutoff-DAY)
        d.arrive(7, 'future', cutoff+1)
        result = d.query()
        groups = result['groups']
        self.assertEqual(groups['all']['first_72h'], dict(numerator=2, denominator=5, pending=2,
                                                          pending_success=1, covered=4))
        self.assertEqual(groups['threads_campaign']['first_72h'], dict(numerator=1, denominator=1, pending=1,
                                                                       pending_success=1, covered=1))
        self.assertEqual(groups['other_verified_invite']['first_72h']['numerator'], 1)
        self.assertEqual(groups['unknown']['first_72h']['numerator'], 0)
        self.assertEqual(groups['all']['first']['numerator'], 4)
        self.assertEqual(result['coverage_gaps']['first_72h']['unknown_source'], 1)

    def test_zero_complete_windows_preserve_known_attendance_and_explain_gaps(self):
        d = self.data
        d.cover(DAY, until=5*DAY)
        d.cover(6*DAY, until=20*DAY)
        for user in range(1, 9):
            d.join(user)
            d.join(user+8, 2*DAY)
            d.join(user+16, 17*DAY)
        d.arrive(1, 'observed-despite-gap', DAY)
        d.arrive(9, 'uncertain-during-gap', 3*DAY, source=None)
        result = d.query()
        self.assertEqual(result['groups']['all']['first'], dict(numerator=1, denominator=24, pending=0,
                                                               pending_success=0, covered=0))
        self.assertEqual(result['groups']['all']['first_72h']['covered'], 15)
        self.assertEqual(result['coverage_gaps']['first'], dict(no_samples=0, before_start=8, after_last=8,
                                                               interrupted=8, unknown_source=1))
        self.assertEqual(result['coverage_gaps']['first_72h']['interrupted'], 0)
        self.assertEqual(result['last_sample'], d.start+20*DAY)
        self.assertEqual(result['no_arrival']['first_72h'], dict(covered=15, unknown=8))
        self.assertEqual(result['no_arrival']['first'], dict(covered=0, unknown=23))
        output = render(result)
        self.assertIn('7 日首次 1／24（比率未知｜全 0', output)
        self.assertIn('加入早於觀測 8｜窗末未覆蓋 8｜中途取樣中斷 8', output)
        self.assertIn('全覆蓋為 0 仍可能有人到場', output)

    def test_no_coverage_samples_are_explicitly_unknown(self):
        d = self.data
        d.join(1)
        result = d.query()
        self.assertIsNone(result['attendance_since'])
        self.assertIsNone(result['last_sample'])
        self.assertEqual(result['coverage_gaps']['first']['no_samples'], 1)
        self.assertIn('0／1（比率未知｜全 0', render(result))

    def test_missing_db_is_not_created(self):
        missing = self.data.outcomes.path.with_name('missing.sqlite3')
        with self.assertRaises(Exception):
            report(missing, self.data.invites.path, 1, self.data.cutoff)
        self.assertFalse(missing.exists())


class SessionLabels(unittest.TestCase):
    def test_known_title_only_without_inference_or_free_text(self):
        from features.club_growth import session_game
        self.assertIsNone(session_game(None, {'profile':'fc'}))
        self.assertIsNone(session_game({'game':'Private note'}, {'game':'EA SPORTS FC'}))
        self.assertEqual(session_game(None, {'game':'Monster Hunter'}), 'Monster Hunter')
        self.assertEqual(session_game({'game':'EA SPORTS FC'}, {}), 'EA SPORTS FC')


class PrivateGrowthReportTests(unittest.IsolatedAsyncioTestCase):
    def interaction(self, user=1):
        return NS(guild_id=1, guild=NS(), user=NS(id=user, roles=[]),
                  response=NS(defer=AsyncMock(), send_message=AsyncMock()), followup=NS(send=AsyncMock()))

    async def test_admin_menu_preview_private_and_rechecks_authority(self):
        from cogs.community_outcomes import CommunityOutcomes
        with TemporaryDirectory() as tmp:
            d = GrowthEvidence(Path(tmp))
            d.join(1, code='mpWqwsJMX3')
            cog = object.__new__(CommunityOutcomes)
            cog.bot = NS(get_cog=lambda name: NS(store=d.invites) if name == 'Invites' else None)
            cog.store = d.outcomes
            cog.excluded = set()
            cog.authorized = AsyncMock(return_value=True)
            inter = self.interaction()
            with patch('cogs.community_outcomes.time.time', return_value=d.cutoff):
                await cog.menu_entry(inter)
                view = inter.response.send_message.call_args.kwargs['view']
                growth = next(button for button in view.children if button.label == '新人到場／邀請來源')
                guest = self.interaction(user=2)
                await growth.callback(guest)
                guest.response.defer.assert_not_awaited()
                self.assertTrue(guest.response.send_message.call_args.kwargs['ephemeral'])
                await growth.callback(inter)
                sent = inter.followup.send.call_args
                self.assertIn('已核實 Threads 投放連結** · 新加入 1', sent.args[0])
                self.assertIn('72 小時首次 0／1（比率未知｜全 0', sent.args[0])
                self.assertTrue(inter.response.defer.call_args.kwargs['ephemeral'])
                self.assertTrue(sent.kwargs['ephemeral'])
                self.assertEqual(sent.kwargs['allowed_mentions'].to_dict(), {'parse': []})
                self.assertEqual(cog.authorized.await_count, 4)
                denied = self.interaction()
                cog.authorized = AsyncMock(side_effect=[True, False])
                await growth.callback(denied)
                self.assertIn('權限已改變', denied.followup.send.call_args.args[0])
                denied = self.interaction()
                cog.authorized = AsyncMock(return_value=False)
                with patch('features.club_growth.report') as query:
                    await growth.callback(denied)
                query.assert_not_called()

    async def test_private_followup_fits_discord_limit_with_large_counts(self):
        from cogs.community_outcomes import CommunityOutcomes
        with TemporaryDirectory() as tmp:
            d = GrowthEvidence(Path(tmp))
            d.join(1)
            d.cover()
            result = d.query()
            maximum = 2**63-1  # Upper bound for SQLite counts.
            for group in result['groups'].values():
                for key, value in group.items():
                    if isinstance(value, dict):
                        for field in value:
                            value[field] = maximum
                    else:
                        group[key] = maximum
            for gaps in result['coverage_gaps'].values():
                for reason in gaps:
                    gaps[reason] = maximum
            for groups in result['no_arrival'].values():
                groups.update(covered=maximum, unknown=maximum)
            cog = object.__new__(CommunityOutcomes)
            cog.bot = NS(get_cog=lambda _: NS(store=d.invites))
            cog.store = d.outcomes
            cog.excluded = set()
            cog.authorized = AsyncMock(return_value=True)
            inter = self.interaction()
            with patch('features.club_growth.report', return_value=result):
                await cog.club_growth_report(inter)
            inter.followup.send.assert_awaited_once()
            sent = inter.followup.send.call_args
            output = sent.args[0]
            self.assertLessEqual(len(output.encode('utf-16-le')) // 2, 2000)
            self.assertIn('100.0%', output)
            self.assertEqual(output.count('72 小時首次'), 4)
            self.assertIn('中途取樣中斷', output)
            self.assertIn('全覆蓋仍未見到場', output)
            self.assertIn('完成遊戲或共同參與仍未知', output)
            self.assertTrue(sent.kwargs['ephemeral'])
            self.assertEqual(sent.kwargs['allowed_mentions'].to_dict(), {'parse': []})

    async def test_disconnected_referral_store_fails_closed(self):
        from cogs.community_outcomes import CommunityOutcomes
        cog = object.__new__(CommunityOutcomes)
        cog.bot = NS(get_cog=lambda _: None)
        cog.store = NS(path=None)
        cog.excluded = set()
        cog.authorized = AsyncMock(return_value=True)
        inter = self.interaction()
        await cog.club_growth_report(inter)
        self.assertIn('缺漏未當作零', inter.followup.send.call_args.args[0])
        self.assertTrue(inter.followup.send.call_args.kwargs['ephemeral'])


if __name__ == '__main__':
    unittest.main()
