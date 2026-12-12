import tempfile
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from features.squad_plans import HK, PlanBook, counts, parse_start


class ScheduledSquadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = datetime(2026, 11, 12, 21, 0, tzinfo=HK)
        self.clock = self.now.timestamp()
        self.path = Path(self.temp.name) / 'plans.json'
        self.book = PlanBook(self.path, lambda: self.clock)

    def create(self, **changes):
        values = dict(guild=1, channel=2, owner=3, game='FC', mode='Clubs',
                      start=self.clock + 3600, party=3, capacity=4)
        values.update(changes)
        p = self.book.create(**values)
        self.book.publish(p['id'], 9)
        return p['id']

    def test_legacy_test_flags_do_not_seed_recommendations_after_restart(self):
        for flag, channel in [('test', 8), ('is_test', 9)]:
            for day in (1, 2):
                self.clock = (self.now - timedelta(days=day)).timestamp()
                key = self.create(channel=channel, mode='Test only')
                self.book.state['plans'][key].update({flag: True, 'status': 'history'})
        self.book._write(self.book.state)
        restored = PlanBook(self.path, self.now.timestamp)
        self.assertEqual(restored.frequent_channels(1, 3, {8, 9}), [])
        for channel in (8, 9):
            self.assertEqual(restored.start_suggestions(1, channel, 3), ([], None))

    def test_local_dates_do_not_silently_roll_over(self):
        self.assertEqual(parse_start('今晚22：00', self.now), int(self.clock + 3600))
        self.assertEqual(parse_start('明天22:00', self.now), int(self.clock + 25 * 3600))
        self.assertEqual(parse_start('2026-11-13 22:00', self.now), int(self.clock + 25 * 3600))
        for value in ['20:00', '今晚10點', '25:00', '2026-02-31 22:00', '2026-12-01 22:00']:
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_start(value, self.now)

    def test_compact_clock_uses_the_current_hong_kong_calendar_day(self):
        from datetime import timezone
        midnight = datetime(2027, 1, 1, 0, 0, tzinfo=HK)
        for raw, hour, minute in [('2130', 21, 30), ('21:30', 21, 30),
                                  ('930', 9, 30), ('０００１', 0, 1)]:
            with self.subTest(raw=raw):
                self.assertEqual(parse_start(raw, midnight.astimezone(timezone.utc)),
                                 int(midnight.replace(hour=hour, minute=minute).timestamp()))
        now = datetime(2026, 12, 31, 21, 30, tzinfo=HK)
        for raw in ('2130', '21:29'):
            with self.assertRaisesRegex(ValueError, '明天'):
                parse_start(raw, now)
        self.assertEqual(parse_start('明天 2130', now),
                         int(midnight.replace(hour=21, minute=30).timestamp()))
        for raw in ('', '21', '2400', '2160', '12345', '21:3'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_start(raw, now)

    def test_common_slots_use_distinct_recent_dates_and_only_own_setup(self):
        schedule = []

        def record(days, hour, minute=30, **changes):
            at = (self.now - timedelta(days=days)).replace(hour=hour, minute=minute)
            schedule.append((at, changes))

        for days in (1, 2, 3):
            record(days, 21)
            record(days, 22, owner=4, mode='private mode')
        for days in (1, 2):
            record(days, 18)
            record(days, 19)
        for days in (4, 5):
            record(days, 16, channel=8)
            record(days, 17, guild=9)
            record(days, 20, analytics_test=True)
            record(days, 15, cancel=True)
            record(days, 14, instant=True)
        for owner in range(10, 14):
            record(6, 12, owner=owner)
        for days in (30, 31):
            record(days, 13)
        for at, changes in sorted(schedule, key=lambda row: row[0]):
            self.clock = at.timestamp() - 60
            cancel = changes.pop('cancel', False)
            key = self.create(start=at.timestamp(), **changes)
            if cancel:
                self.book.act(key, 3, 'cancel')
        self.clock = self.now.replace(hour=22).timestamp()
        book = PlanBook(self.path, lambda: self.clock)
        starts, setup = book.start_suggestions(1, 2, 3)
        self.assertEqual([s.strftime('%d/%m %H:%M') for s in starts],
                         ['13/11 21:30', '12/11 22:30', '13/11 18:30'])
        self.assertEqual(setup, ('FC', 'Clubs'))
        self.assertIsNone(book.start_suggestions(1, 2, 3, game='GTA')[1])
        self.assertEqual(book.start_suggestions(1, 2, 4)[1], ('FC', 'private mode'))
        self.assertIsNone(book.start_suggestions(1, 2, 99)[1])
        self.assertEqual(book.start_suggestions(99, 99, 3), ([], None))
        self.assertEqual(book.frequent_channels(1, 3, {8, 2, 7}), [2, 8])
        self.assertEqual(book.frequent_channels(1, 3, {8}), [8])
        self.assertEqual(book.frequent_channels(1, 4, {8, 2}), [2])
        self.assertEqual(book.frequent_channels(1, 99, {2, 8}), [])

    def test_party_includes_host_and_capacity_is_optional(self):
        self.assertEqual(counts('3', '2'), (3, 5))
        self.assertEqual(counts('1', ''), (1, None))
        for party, missing in [('0', ''), ('3', '0'), ('abc', '2'), ('100', '1')]:
            with self.assertRaises(ValueError):
                counts(party, missing)

    def test_duplicate_host_and_full_rsvps(self):
        key = self.create()
        with self.assertRaises(ValueError):
            self.book.act(key, 3, 'join')
        self.book.act(key, 4, 'join')
        for user in [4, 5]:
            with self.assertRaises(ValueError):
                self.book.act(key, user, 'join')
        self.book.act(key, 4, 'leave')
        self.book.act(key, 5, 'join')
        self.assertEqual(self.book.get(key)['members'], [5])

    def test_last_place_is_atomic(self):
        key = self.create()
        def attempt(user):
            try:
                self.book.act(key, user, 'join')
                return True
            except ValueError:
                return False
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(attempt, range(10, 30)))
        self.assertEqual(sum(results), 1)
        self.assertEqual(len(PlanBook(self.path).get(key)['members']), 1)

    def test_only_host_edits_admin_can_cancel(self):
        key = self.create()
        p = self.book.get(key)
        changes = {k: p[k] for k in ['game', 'mode', 'start', 'party', 'capacity']}
        with self.assertRaises(ValueError):
            self.book.act(key, 8, 'edit', changes=changes, admin=True)
        with self.assertRaises(ValueError):
            self.book.act(key, 8, 'cancel')
        self.book.act(key, 8, 'cancel', admin=True)
        with self.assertRaises(ValueError):
            self.book.act(key, 4, 'join')

    def test_edit_keeps_rsvps_and_rejects_overfill(self):
        key = self.create()
        self.book.act(key, 4, 'join')
        p = self.book.get(key)
        changes = {k: p[k] for k in ['game', 'mode', 'start', 'party', 'capacity']}
        changes.update(mode='Rush', capacity=5)
        self.book.act(key, 3, 'edit', changes=changes)
        self.assertEqual(self.book.get(key)['unconfirmed'], [4])
        self.book.act(key, 4, 'join')
        self.book.act(key, 5, 'join')
        changes['capacity'] = 4
        with self.assertRaises(ValueError):
            self.book.act(key, 3, 'edit', changes=changes)
        self.assertEqual(self.book.get(key)['members'], [4, 5])

    def test_expiry_survives_restart_and_marks_card_dirty(self):
        key = self.create()
        self.clock += 3601
        self.book = PlanBook(self.path, lambda: self.clock)
        self.book.expire()
        self.assertEqual(self.book.get(key)['status'], 'due')
        self.book.act(key, 4, 'join')
        self.book.act(key, 4, 'leave')
        self.assertTrue(self.book.get(key)['dirty'])

    def test_ambiguous_post_is_not_published_or_replayed(self):
        p = self.book.create(guild=1, channel=2, owner=3, game='FC', mode='',
                             start=self.clock + 3600, party=1, capacity=None)
        restarted = PlanBook(self.path, lambda: self.clock)
        self.assertEqual(restarted.get(p['id'])['status'], 'posting')
        self.assertIsNone(restarted.get(p['id'])['message'])
        with self.assertRaises(ValueError):
            restarted.act(p['id'], 4, 'join')

    def test_storage_failure_does_not_accept_a_phantom_rsvp(self):
        key = self.create()
        with patch('features.squad_plans.atomic_write_json', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.book.act(key, 4, 'join')
        self.assertEqual(self.book.get(key)['members'], [])

    def test_limit_active_plans(self):
        for _ in range(3):
            self.create()
        with self.assertRaises(ValueError):
            self.create()

    def test_discord_extension_and_persistent_controls(self):
        # A subprocess avoids the lightweight Discord fakes used by other suites.
        check = subprocess.run([sys.executable, '-c', '''
import sys
try:
    import discord
except ModuleNotFoundError:
    sys.exit(77)
import asyncio
from cogs.squad_plans import PlanView, PlanEntry, PlanForm, ManageView, card, SquadPlans
from types import SimpleNamespace
async def check():
    p = dict(id='test', game='FC', mode='Clubs', status='open', owner=3,
             start=2000000000, party=3, capacity=5, members=[4], message=9)
    assert PlanView(None, p).is_persistent()
    assert PlanEntry(None).is_persistent()
    assert len(PlanView(None, p).children) == 6
    assert len(PlanForm(None, SimpleNamespace(id=2, category=None)).children) == 5
    assert '4／5' in card(p).fields[0].name
    view = ManageView(None, 'test', False, False)
    assert all(button.disabled for button in view.children)
    view = ManageView(None, 'test', False, True)
    assert view.edit.disabled and not view.cancel.disabled
    p['status'] = 'cancelled'
    assert [button.disabled for button in PlanView(None, p).children] == [True, True, False, True, False, False]
    assert SquadPlans.plan.name == '約局'
asyncio.run(check())
'''], capture_output=True, text=True)
        if check.returncode == 77:
            self.skipTest('discord.py unavailable locally; CI installs locked dependencies')
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)


if __name__ == '__main__':
    unittest.main()
