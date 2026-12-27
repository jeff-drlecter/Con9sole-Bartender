"""Process-loss tests using the real voice tick and synthetic SQLite ledgers only."""
import asyncio
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import cogs.community_levels as levels
from core.sqlite_storage import connect_sqlite
from features.community_levels import Ledger, TZ, calendar, threshold
from features.level_migration import create_backup, restore_backup

MONDAY = datetime(2026, 12, 14, tzinfo=TZ).timestamp()
JOIN = MONDAY - 10000
STAMP = MONDAY + 9


def setup_cog(path, *, pair=False, joined=JOIN):
    guild = NS(id=1, afk_channel=None, stage_channels=[])
    channel = NS(id=30, guild=guild, category_id=None)
    guild.voice_channels = [channel]
    def member(uid):
        state = NS(channel=channel, self_stream=uid == 10, self_deaf=False, deaf=False,
                   afk=False, suppress=False)
        return NS(id=uid, guild=guild, voice=state, bot=False, roles=[], premium_since=True,
                  joined_at=datetime.fromtimestamp(joined, timezone.utc))
    guild.members = channel.members = [member(10)] + ([member(11)] if pair else [])
    guild.get_member = lambda uid: next((m for m in guild.members if m.id == uid), None)
    cog = levels.CommunityLevels(NS(get_guild=lambda gid: guild if gid == 1 else None,
                                    is_ready=lambda: True))
    cog.ledger = Ledger(path)
    cog.cfg = cog.ledger.settings(1)
    cog.gateway_confirmed = True
    cog.repair_pending = AsyncMock()
    cog.apply_rewards = AsyncMock()
    cog.task_credit = AsyncMock()
    return cog, guild, channel


async def tick(cog, channel, seconds=310):
    cog.reconcile_voice_members(channel, 0)
    with patch.object(levels, 'time', NS(monotonic=lambda: seconds, time=lambda: STAMP)):
        await levels.CommunityLevels.voice_tick.coro(cog)


async def crash(stage):
    folder = Path(os.environ['DRINK_DATA_DIR']).resolve(strict=True)
    if not folder.name.startswith('c932-voice-'):
        raise RuntimeError('requires an isolated fixture')
    path = folder / 'voice.sqlite3'
    path.touch(exist_ok=False)
    with patch.object(levels.config, 'GUILD_ID', 1):
        cog, _, channel = setup_cog(path)
        cog.cfg = cog.ledger.configure(1, mode='active')
        if stage == 'before':
            reserve = cog.ledger._reserve
            def stop_before(*args):
                if reserve(*args):
                    os._exit(81)
            cog.ledger._reserve = stop_before
        elif stage == 'during':
            record = cog.ledger._record_award
            def stop_during(*args):
                if record(*args):
                    os._exit(82)
            cog.ledger._record_award = stop_during
        elif stage == 'after':
            async def stop_after(*args):
                os._exit(83)
            cog.apply_rewards = stop_after
        await tick(cog, channel)
        raise AssertionError('did not reach interruption')


class VoiceRecovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(levels.config, 'GUILD_ID', 1))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='c932-voice-')))
        self.path = self.root / 'voice.sqlite3'

    def rows(self, query):
        with connect_sqlite(self.path) as db:
            return db.execute(query).fetchall()

    def pending(self):
        return self.rows('SELECT event,amount FROM voice_pending ORDER BY amount DESC')

    async def abrupt(self, stage, code):
        child = await asyncio.create_subprocess_exec(
            sys.executable, '-B', '-m', 'tests.test_voice_exp_recovery', stage,
            cwd=Path(__file__).resolve().parents[1],
            env={'DRINK_DATA_DIR': str(self.root), 'TMPDIR': str(self.root)})
        try:
            self.assertEqual(await asyncio.wait_for(child.wait(), 15), code)
        finally:
            if child.returncode is None:
                child.kill()
                await child.wait()

    async def restart(self, *, joined=JOIN, present=True):
        cog, guild, _ = setup_cog(self.path, joined=joined)
        if not present:
            guild.members.clear()
        await cog.on_ready()
        await cog.on_resumed()
        cog.task_credit.assert_not_awaited()
        cog.apply_rewards.assert_not_awaited()
        return cog.ledger

    def verify_pair(self, ledger):
        self.assertEqual(self.pending(), [])
        self.assertEqual(ledger.profile(1, 10)['total'], 26)
        self.assertEqual(ledger.profile(1, 10)['voice'], 26)
        self.assertEqual(ledger.daily_task_count(1, 10, 'voice', STAMP), 0)
        self.assertEqual(self.rows('SELECT count(*) FROM xp_events'), [(2,)])
        self.assertEqual(self.rows('SELECT week,points FROM periods ORDER BY week'),
                         [(calendar(MONDAY-1)[1], 1), (calendar(STAMP)[1], 25)])
        self.assertEqual(self.rows('SELECT total,old_total FROM role_jobs'), [(26, 0)])
        self.assertEqual(self.rows('SELECT bucket,stamp FROM cooldowns'), [('voice', STAMP)])

    async def test_loss_before_first_commit_does_not_invent_an_interval(self):
        await self.abrupt('before', 81)
        self.assertEqual((await self.restart()).profile(1, 10)['total'], 0)
        for table in ('voice_pending', 'xp_events', 'role_jobs', 'cooldowns', 'receipts'):
            self.assertFalse(self.rows('SELECT * FROM ' + table))

    async def test_loss_inside_award_reopens_both_at_original_rates_and_weeks(self):
        await self.abrupt('during', 82)
        self.assertEqual([amount for _, amount in self.pending()], [25, 1])
        self.assertFalse(self.rows('SELECT * FROM xp_events'))
        Ledger(self.path).configure(1, voice_xp=77)
        self.verify_pair(await self.restart())
        self.verify_pair(await self.restart())

    async def test_loss_after_commit_before_rewards_no_replay(self):
        await self.abrupt('after', 83)
        self.verify_pair(Ledger(self.path))
        self.verify_pair(await self.restart())

    async def stage(self, *, pair=False, seconds=310, interval=300):
        cog, guild, channel = setup_cog(self.path, pair=pair)
        cog.cfg = cog.ledger.configure(1, mode='active', voice_interval=interval)
        with patch.object(cog.ledger, '_record_award', side_effect=sqlite3.OperationalError('fixture')):
            with self.assertRaises(sqlite3.OperationalError):
                await tick(cog, channel, seconds)
        cog.apply_rewards.assert_not_awaited()
        self.assertTrue(self.pending())
        return cog.ledger

    async def test_concurrent_restarts_and_duplicate_share_use_one_receipt(self):
        ledger = await self.stage()
        regular, share = [event for event, _ in self.pending()]
        session = share.split(':')[3]
        def reopen():
            return Ledger(self.path).ensure_membership(1, 10, JOIN, STAMP+1)
        self.assertTrue(all(await asyncio.gather(*(asyncio.to_thread(reopen) for _ in range(6)))))
        self.assertEqual(ledger.settle_voice(1, 10, JOIN, ordinary=(regular, STAMP),
                         shares=[(30, session, 1, MONDAY-1)]), (False, None))
        self.verify_pair(ledger)

    async def test_disconnected_or_missing_membership_and_pause_hold(self):
        ledger = await self.stage()
        await self.restart(present=False)
        await self.restart(joined=JOIN-1)
        ledger.configure(1, mode='off')
        await self.restart()
        ledger.configure(1, mode='preview')
        await self.restart()
        self.assertEqual(len(self.pending()), 2)
        self.assertEqual(ledger.profile(1, 10)['total'], 0)
        ledger.configure(1, mode='active')
        self.verify_pair(await self.restart())

    async def test_new_join_cannot_inherit_old_pending_even_when_balances_retained(self):
        ledger = await self.stage()
        ledger.configure(1, clear_on_leave=False)
        await self.restart(joined=STAMP+1)
        self.assertFalse(self.pending())
        self.assertEqual(ledger.profile(1, 10)['total'], 0)
        self.assertFalse(self.rows('SELECT * FROM role_jobs'))

    async def test_departure_removes_pending_and_fences_old_generation(self):
        ledger = await self.stage()
        ledger.member_left(1, 10, STAMP+1, JOIN)
        await self.restart()
        self.assertFalse(self.pending())
        self.assertFalse(self.rows('SELECT * FROM xp'))
        await self.restart(joined=STAMP+3)
        self.assertEqual(ledger.profile(1, 10)['total'], threshold(5))
        self.assertFalse(self.rows('SELECT * FROM xp_events'))

    async def test_cutover_and_conflicting_evidence_never_replace_history(self):
        ledger = await self.stage()
        event = self.pending()[0][0]
        with connect_sqlite(self.path) as db:
            db.execute("INSERT INTO xp_events VALUES(1,?,99,'voice',25,?)", (event, STAMP))
        ledger.configure(1, cutover_at=MONDAY)
        await self.restart()
        self.assertEqual(len(self.pending()), 2)
        self.assertEqual(ledger.profile(1, 10)['total'], 0)
        self.assertEqual(ledger.event_proof(1, event), (99, 25, STAMP))

    async def test_regular_pair_only_no_stream_no_replay_of_completed_daily_bonus(self):
        cog, guild, channel = setup_cog(self.path, pair=True)
        cog.cfg = cog.ledger.configure(1, mode='active')
        guild.members[0].voice.self_stream = False
        cog.ledger.ensure_membership(1, 10, JOIN, STAMP)
        day = calendar(STAMP)[0]
        self.assertEqual(cog.ledger.daily_bonus(1, 10, day, STAMP), (0, 5))
        with patch.object(cog.ledger, '_record_award', side_effect=sqlite3.OperationalError('fixture')):
            with self.assertRaises(sqlite3.OperationalError):
                await tick(cog, channel)
        self.assertEqual(self.pending(), [(f'v:30:10:{int(STAMP)}', 25)])
        ledger = await self.restart()
        self.assertEqual(ledger.profile(1, 10)['total'], 30)
        self.assertIsNone(ledger.daily_bonus(1, 10, day, STAMP))
        self.assertEqual(ledger.daily_task_count(1, 10, 'voice', STAMP), 1)

    async def test_no_staging_for_exclusions_or_disconnect_during_eligibility(self):
        cog, guild, channel = setup_cog(self.path)
        cog.cfg = cog.ledger.configure(1, mode='active', excluded_roles=[9])
        guild.members[0].roles = [NS(id=9)]
        await tick(cog, channel)
        guild.members[0].roles = []
        original = cog.ensure_current_membership
        async def disconnect(*args):
            ok = await original(*args)
            await cog.on_disconnect()
            return ok
        cog.ensure_current_membership = disconnect
        await tick(cog, channel)
        self.assertFalse(cog.gateway_confirmed)
        self.assertFalse(self.pending())
        self.assertFalse(self.rows('SELECT * FROM xp_events'))
        self.assertFalse(self.rows('SELECT * FROM receipts'))

    async def test_share_only_multiple_segments_no_cooldown(self):
        ledger = await self.stage(seconds=610, interval=900)
        self.assertEqual([amount for _, amount in self.pending()], [1, 1])
        await self.restart()
        self.assertEqual(ledger.profile(1, 10)['voice'], 2)
        self.assertEqual(ledger.daily_task_count(1, 10, 'voice', STAMP), 0)
        self.assertFalse(self.rows('SELECT * FROM cooldowns'))

    async def test_pair_recovers_only_observed_member_and_preserves_task_proof(self):
        ledger = await self.stage(pair=True)
        await self.restart()
        self.assertEqual(ledger.daily_task_count(1, 10, 'voice', STAMP), 1)
        self.assertEqual(ledger.profile(1, 10)['voice'], 26)
        self.assertEqual(ledger.profile(1, 11)['voice'], 0)
        self.assertEqual(self.rows('SELECT DISTINCT source FROM xp_events'), [('voice',)])

    async def test_cooldown_rejection_still_allows_share_but_no_teammate_task(self):
        cog, _, channel = setup_cog(self.path, pair=True)
        cog.cfg = cog.ledger.configure(1, mode='active')
        cog.ledger.award(1, 10, 'voice', 'vsolo:30:10:prior', STAMP-10)
        with patch('features.daily_bar.get_daily_bar_task', return_value=NS(key='voice')):
            await tick(cog, channel)
        self.assertEqual(cog.ledger.profile(1, 10)['voice'], 26)
        self.assertEqual(cog.ledger.daily_task_count(1, 10, 'voice', STAMP), 0)
        cog.task_credit.assert_awaited_once()
        self.assertEqual(cog.task_credit.await_args.args[0].user.id, 11)
        self.assertFalse(self.pending())

    async def test_later_award_and_receipt_expiry_do_not_rewind_cooldown(self):
        ledger = await self.stage()
        event = self.pending()[0][0]
        later = STAMP+8*86400
        ledger.award(1, 10, 'voice', 'later', later)
        await self.restart()
        self.assertEqual(ledger.profile(1, 10)['voice'], 51)
        self.assertEqual(ledger.settle_voice(1, 10, JOIN, ordinary=(event, later+301)), (False, None))
        self.assertEqual(self.rows('SELECT stamp FROM cooldowns'), [(later,)])

    async def test_backup_restore_forces_pause_preserves_pending_and_old_schema(self):
        ledger = await self.stage()
        backup = self.root / 'snapshot.db'
        digest = create_backup(ledger, backup)
        ledger.configure(1, mode='off')
        restore_backup(ledger, backup, expected_sha=digest, guild=1, checkpoint_path=self.root/'checkpoint')
        self.assertEqual(ledger.settings(1)['mode'], 'off')
        await self.restart()
        self.assertEqual(len(self.pending()), 2)
        ledger.configure(1, mode='active')
        self.verify_pair(await self.restart())
        legacy = self.root / 'legacy.db'
        old = Ledger(legacy)
        old.configure(1, mode='off')
        old.adjust(1, 10, 99, 50, 'fixture', JOIN)
        with connect_sqlite(legacy) as db:
            db.execute('DROP TABLE voice_pending')
        snap = self.root / 'legacy-snapshot.db'
        digest = create_backup(old, snap)
        ledger.configure(1, mode='off')
        restore_backup(ledger, snap, expected_sha=digest, guild=1, checkpoint_path=self.root/'checkpoint2')
        self.assertFalse(self.pending())
        self.assertEqual(ledger.profile(1, 10)['total'], 50)


if __name__ == '__main__':
    asyncio.run(crash(sys.argv[1]))
