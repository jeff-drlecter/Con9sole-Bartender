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

    def cover(self, offset=0):
        with connect_sqlite(self.outcomes.path) as db:
            db.execute('INSERT INTO outcome_coverage VALUES(?, ?, ?, ?)',
                       (1, 'synthetic-coverage', self.start+offset, self.cutoff))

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
