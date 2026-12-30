"""Exercise the real schedule, backup, cutover and restart entry points offline."""
from contextlib import closing
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from cogs import squad_plans
from features.plan_delivery import options
from features.plan_positions import FC, GAME_LABELS, MODE_PRESETS, config
from features.squad_plans import PlanBook
from scripts import inspect_round_readiness as guard
from scripts.preflight_release import command, compare, scheduled_check


ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / 'scripts/inspect_round_readiness.py').read_text()


class ScheduledRelease(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / 'cogs').mkdir()
        self.policy = self.root / 'scripts/scheduled_restart.version'
        self.policy.parent.mkdir()
        self.policy.write_bytes((ROOT / 'scripts/scheduled_restart.version').read_bytes())
        self.file = self.root / 'squad_plans.json'
        self.now = int(time.time())
        self.book = PlanBook(self.file, clock=lambda: self.now - 600)
        self.key = self.create(10, 11)
        (self.root / 'squad_cards.json').write_text('{"sessions":{}}')
        with closing(sqlite3.connect(self.root / 'community_stats.sqlite3')) as db:
            db.executescript("CREATE TABLE squad_interest_delivery(session_id TEXT,users TEXT,state TEXT);"
                             "CREATE TABLE squad_ended_sessions(session_id TEXT); CREATE TABLE squad_card_posts(state TEXT);")

    def create(self, owner, message):
        row = self.book.create(guild=2, channel=3, owner=owner, game="TFT", mode="Duo",
                               start=self.now+7200, party=1, capacity=4, assembly_host=True,
                               delivery_options=options(1, 4))
        self.book.publish(row['id'], message)
        return row['id']

    def inspect(self):
        return guard.inspect(self.root, {}, app_root=self.root, snapshot=True)

    def blocked(self):
        with self.assertRaises(ValueError):
            guard.require_idle(self.inspect(), preserve_instant=True)

    def change(self, **fields):
        book = json.loads(self.file.read_bytes())
        book['plans'][self.key].update(fields)
        self.file.write_text(json.dumps(book))

    def join(self):
        p = self.book.act(self.key, 20, 'join_due', generation=1)
        self.book.availability(self.key, 'available')
        self.book.clean(self.key, p['revision'])
        self.blocked()  # host notification still queued
        delivery = p['delivery']
        delivery['notices'][0].update(state='sent', message=123, attempted=self.now-501,
                                      delivered=self.now-500, recipients=[p['owner']])
        self.change(delivery=delivery)
        self.book = PlanBook(self.file)

    def test_strict_read_and_all_other_vetoes(self):
        result = self.inspect()
        self.assertTrue(result['resumable_scheduled'])
        self.assertFalse(result['resumable_instant_only'])
        guard.require_idle(result, preserve_instant=True)
        with self.assertRaises(ValueError):
            guard.require_idle(result)
        with self.assertRaises(ValueError):
            guard.require_idle(dict(result, voice_records_verified=True, receipt_origin_column=True),
                               preserve_instant=True, emergency=True)
        for field in result:
            if field.endswith('_present') and field != 'active_plans_present':
                with self.subTest(field=field), self.assertRaises(ValueError):
                    guard.require_idle({**result, field: True}, preserve_instant=True)
        for key in ('plan_memory_only_possible', 'plan_policy_installed'):
            for bad in (None, 1, 'false', not result[key]):
                with self.assertRaises(ValueError):
                    guard.require_idle({**result, key: bad}, preserve_instant=True)
        for bad in (False, 1, 'true', None):
            with self.assertRaises(ValueError):
                guard.require_idle(dict(result, resumable_scheduled=bad), preserve_instant=True)

    def test_first_install_cannot_grant_itself_the_scheduled_exception(self):
        self.assertTrue(self.inspect()['resumable_scheduled'])
        digest = self.inspect()['plan_snapshot']
        valid = self.policy.read_bytes()
        self.policy.unlink()
        # The candidate's own module is on PYTHONPATH, but the running image is old.
        report = self.run_inline('-c', SOURCE, '--report-plans')
        self.assertFalse(json.loads(report.stdout)['resumable_scheduled'])
        self.assertFalse(json.loads(report.stdout)['plan_policy_installed'])
        for action in (('--record-plans',), ('--match-plans', digest)):
            held = self.run_inline('-c', SOURCE, '--require-idle', *action)
            self.assertNotEqual(held.returncode, 0)
            self.assertIn('active_plans_present', held.stderr)
            self.assertNotIn('checked_plans=', held.stdout)
        for bad in (b'', b'unknown', valid + valid):
            self.policy.write_bytes(bad)
            self.blocked()
        self.policy.unlink()
        self.policy.symlink_to(ROOT / 'scripts/scheduled_restart.version')
        self.blocked()
        self.policy.unlink()
        self.book = PlanBook(self.file)
        self.book.act(self.key, 10, 'cancel')
        self.book.clean(self.key)
        idle = self.run_inline('-c', SOURCE, '--require-idle', '--record-plans')
        self.assertEqual(idle.returncode, 0, idle.stderr)
        self.assertIn('scheduled_check=none', idle.stdout)

    def test_one_unsafe_plan_stops_all(self):
        self.create(12, 13)
        self.join()
        guard.require_idle(self.inspect(), preserve_instant=True)
        before = self.file.read_bytes()
        p = self.book.get(self.key)
        a, d = p['assembly'], p['delivery']
        for changes in (
                dict(status='gathering'), dict(status='live'), dict(status='due'), dict(status='posting'),
                dict(instant=True), dict(analytics_test=True), dict(voice=9), dict(voice_attempt=True),
                dict(session='old'), dict(future_feature=True), dict(dirty=True), dict(message=None),
                dict(message=13), dict(availability='card_deleted'), dict(availability='denied'),
                dict(community_rooms_pending=[3]), dict(start=self.now-1), dict(origin='unknown'),
                dict(members=[20,20]), dict(unconfirmed=[20]), dict(assembly=dict(a, waiting=[20])),
                dict(assembly=dict(a, opened=True)), dict(assembly=dict(a, retired=[99])),
                dict(delivery=dict(d, event={'state':'linked','id':99})),
                dict(delivery=dict(d, settings=dict(d['settings'], minimum=2))),
                dict(delivery=dict(d, settings=dict(d['settings'], auto_event=None, minimum=1))),
                dict(delivery=dict(d, notices=[dict(d['notices'][0], message=None)])),
                dict(delivery=dict(d, notices=[dict(d['notices'][0], future_field=True)])),
                dict(delivery=dict(d, notices=[dict(d['notices'][0], recipients=[53])])),
                dict(positions={}),
                *(dict(delivery=dict(d, notices=[dict(d['notices'][0], state=s)]))
                  for s in ('sending','unknown','future'))):
            with self.subTest(fields=list(changes)):
                self.file.write_bytes(before)
                self.change(**changes)
                self.blocked()

    async def test_fc_restart_preserves_compatible_choices_and_roster(self):
        self.change(guild=config.GUILD_ID, channel=FC, game=GAME_LABELS['fc'], mode=MODE_PRESETS['fc'][0])
        self.book = PlanBook(self.file, clock=lambda: self.now - 600)
        self.join()
        self.book.act(self.key, 20, 'remind_on')
        self.book.act(self.key, 21, 'late')
        p = self.book.act(self.key, 21, 'remind_off')
        self.book.clean(self.key, p['revision'])
        p = self.book.get(self.key)
        before = self.file.read_bytes()
        page, _ = self.book.positions.apply(self.book, p, 20)
        ticket, summary = self.book.positions.apply(self.book, p, 20, page=page, value='GK')
        self.assertIn('GK × 1', summary)
        self.assertNotEqual(before, self.file.read_bytes())
        self.assertNotIn(b'GK', self.file.read_bytes())
        self.blocked()  # a new signup still has an outstanding notice
        d = p['delivery']
        d['notices'][-1].update(state='sent', message=124, attempted=self.now, delivered=self.now,
                                recipients=[p['owner']])
        self.change(delivery=d)
        self.assertFalse(self.inspect()['plan_memory_only_possible'])
        guard.require_idle(self.inspect(), preserve_instant=True)
        first = self.run_inline('-c', SOURCE, '--require-idle', '--record-plans')
        backup = self.run_inline('-c', (ROOT/'scripts/backup_runtime.py').read_text(), 'a'*40)
        digest = compare(first.stdout, backup.stdout)
        self.assertEqual(scheduled_check(first.stdout, digest), digest)
        self.assertFalse(list((self.root/'release_backups').rglob('*.tmp')))
        self.assertEqual(self.run_inline('-c', SOURCE, '--require-idle', '--match-plans', digest).returncode, 0)
        from scripts.verify_release import check_scheduled
        with patch.dict(os.environ, DRINK_DATA_DIR=str(self.root)):
            check_scheduled(digest)
        # Same inline postcheck as the workflow with nine offline stand-ins.
        from scripts.verify_release import CHECKS
        for name in CHECKS:
            (self.root/'scripts'/f'{name}.py').write_text('pass')
        post = self.run_inline('-c', (ROOT/'scripts/verify_release.py').read_text(), 'b'*40, digest)
        self.assertEqual(post.returncode, 0, post.stderr)
        self.assertEqual(post.stdout.count('Passed verify_'), 9)
        self.assertIn('Scheduled plan book matches verified backup', post.stdout)
        p = PlanBook(self.file).get(self.key)
        before = self.file.read_bytes()
        bot = Mock()
        with patch.object(squad_plans, 'DATA_DIR', self.root):
            cog = squad_plans.SquadPlans(bot)
        with patch.object(cog.tick, 'start'):
            await cog.cog_load()
        await cog.tick()
        await cog.tick()
        self.assertEqual([c.kwargs.get('message_id') for c in bot.add_view.call_args_list], [None, 11])
        self.assertEqual(cog.book.get(self.key), p)
        self.assertEqual(p['members'], [20, 21])
        self.assertEqual(p['late'], [21])
        self.assertEqual(p['assembly']['members'], [20])
        self.assertEqual(p['reminders'], [20])
        self.assertEqual(p['withdrawn'], [21])
        self.assertEqual(len(cog.book.positions.entries), 1)
        self.assertIsNone(cog.book.positions.apply(cog.book, p, 20, page=ticket, value='CM'))
        current, fresh = cog.book.positions.apply(cog.book, p, 20)
        self.assertIn('你：GK', fresh)
        bot.get_channel.assert_not_called()
        self.assertEqual(before, self.file.read_bytes())

        cog.book.positions.apply(cog.book, p, 20, page=current, value='CM')
        self.assertNotEqual(self.run_inline('-c', SOURCE, '--require-idle', '--match-plans', digest).returncode, 0)
        self.assertEqual(PlanBook(self.file).positions.entries[self.key, 20].choice, 'CM')

    def test_picker_requires_current_compatible_readable_and_unexpired_file(self):
        self.change(guild=config.GUILD_ID, channel=FC, game=GAME_LABELS['fc'], mode=MODE_PRESETS['fc'][0])
        book = PlanBook(self.file)
        p = book.get(self.key)
        page, _ = book.positions.apply(book, p, 10)
        book.positions.apply(book, p, 10, page=page, value='GK')
        snap = self.inspect()
        self.assertTrue(snap['resumable_scheduled'])
        saved = self.file.read_bytes()
        private, = self.root.glob('*.fc-*.tmp')
        self.assertEqual(private.stat().st_mode & 0o777, 0o600)
        original = private.read_bytes()
        self.policy.write_bytes(b'durable-plan-v2\n')
        self.blocked()
        self.policy.write_bytes((ROOT/'scripts/scheduled_restart.version').read_bytes())
        with patch.object(guard.time, 'time', return_value=self.now+5500):
            self.blocked()
        for change in (dict(message=70), dict(owner=90), dict(revision=12), dict(start=p['start']+300)):
            self.change(**change)
            self.blocked()
            self.file.write_bytes(saved)
        private.write_bytes(b'{}')
        self.blocked()
        from scripts.verify_release import check_scheduled
        with patch.dict(os.environ, DRINK_DATA_DIR=str(self.root)), self.assertRaises(SystemExit):
            check_scheduled(snap['plan_snapshot'])
        private.write_bytes(original)
        private.chmod(0o644)
        self.blocked()
        private.unlink()
        self.blocked()
        failed = PlanBook(self.file)
        self.assertTrue(failed.positions.unavailable)
        self.assertEqual(failed.get(self.key), p)
        self.assertEqual(self.file.read_bytes(), saved)

    def test_running_picker_never_overwrites_unreconciled_receipt(self):
        self.change(guild=config.GUILD_ID, channel=FC, game=GAME_LABELS['fc'], mode=MODE_PRESETS['fc'][0])
        book = PlanBook(self.file)
        p = book.get(self.key)
        page, _ = book.positions.apply(book, p, 10)
        book.positions.apply(book, p, 10, page=page, value='GK')
        saved = self.file.read_bytes()
        private, = self.root.glob('*.fc-*.tmp')
        original = private.read_bytes()
        for damage in ('missing', 'permissions', 'mismatch'):
            with self.subTest(damage=damage):
                private.write_bytes(original)
                private.chmod(0o600)
                self.file.write_bytes(saved)
                book = PlanBook(self.file)
                page, _ = book.positions.apply(book, p, 10)
                if damage == 'missing':
                    private.unlink()
                elif damage == 'permissions':
                    private.chmod(0o644)
                else:
                    private.write_bytes(b'{}')
                self.blocked()
                self.assertIsNone(book.positions.apply(book, p, 10, page=page, value='CM'))
                self.assertTrue(book.positions.unavailable)
                self.assertEqual(saved, self.file.read_bytes())
                book.act(self.key, 20, 'join_only', generation=1)
                self.assertIn(20, book.get(self.key)['members'])
                self.assertEqual(book.state['fc_choices_v1'], json.loads(saved)['fc_choices_v1'])
                self.blocked()

    def test_picker_also_protects_host_only_instant_and_mixed_book(self):
        policy = self.policy.read_bytes()
        self.policy.write_bytes(b'durable-plan-v2\n')
        row = self.book.create(guild=config.GUILD_ID, channel=FC, owner=12, game=GAME_LABELS['fc'],
                               mode=MODE_PRESETS['fc'][0], party=1, capacity=4, start=self.now-600,
                               instant=True, delivery_options=options(1, 4, instant=True))
        self.book.publish(row['id'], 13)
        self.blocked()
        self.book.act(self.key, 10, 'cancel')
        self.book.clean(self.key)
        self.assertTrue(self.inspect()['plan_memory_only_possible'])
        self.assertFalse(self.inspect()['resumable_instant_only'])
        self.blocked()
        self.policy.write_bytes(policy)
        self.assertTrue(self.inspect()['resumable_scheduled'])
        self.assertFalse(self.inspect()['resumable_instant_only'])

    def boot(self):
        bot = Mock()
        with patch.object(squad_plans, 'DATA_DIR', self.root):
            cog = squad_plans.SquadPlans(bot)
        return cog, bot

    async def test_joined_instant_alone_needs_full_backup_and_no_inflight_work(self):
        self.book.act(self.key, 10, 'cancel')
        self.book.clean(self.key)
        row = self.book.create(guild=2, channel=3, owner=12, game='TFT', mode='Duo',
                               party=1, capacity=4, start=self.now-600, instant=True,
                               delivery_options=options(1, 4, instant=True, notices=False))
        self.key = row['id']
        self.book.publish(self.key, 13)
        self.book.act(self.key, 12, 'edit', changes=dict(game='TFT', mode='Duo', start=row['start'],
                                                         party=2, capacity=4))
        self.book.availability(self.key, 'available')
        self.book.clean(self.key)
        self.blocked()  # A host-only edit is not a signup.
        self.book.act(self.key, 21, 'late')
        self.book.act(self.key, 21, 'remind_on')
        self.book.availability(self.key, 'available')
        self.book.clean(self.key)
        before = self.file.read_bytes()
        p = self.book.get(self.key)
        result = self.inspect()
        self.assertFalse(result['resumable_instant_only'])
        self.assertTrue(result['resumable_scheduled'])
        guard.require_idle(result, preserve_instant=True)
        cog, bot = self.boot()
        with patch.object(cog.tick, 'start'):
            await cog.cog_load()
        await cog.tick()
        await cog.tick()
        self.assertEqual(cog.book.get(self.key), p)
        self.assertEqual([c.kwargs.get('message_id') for c in bot.add_view.call_args_list], [None, 11, 13])
        bot.get_channel.assert_not_called()
        self.assertEqual(self.file.read_bytes(), before)
        for when in (p['start'] + 299, p['start'] + 21600 - guard.SCHEDULED_MARGIN):
            with patch.object(guard.time, 'time', return_value=when):
                self.blocked()
        for fields in (dict(assembly={}), dict(voice=9), dict(origin='scheduled'),
                       dict(withdrawn=[21]), dict(delivery=dict(p['delivery'], seen=[]))):
            self.file.write_bytes(before)
            self.change(**fields)
            self.blocked()
        self.file.write_bytes(before)
        self.policy.unlink()
        self.blocked()

    def sent_assembly(self):
        self.join()
        self.change(guild=config.GUILD_ID, start=self.now-400)
        self.book = PlanBook(self.file, clock=lambda: self.now)
        self.book.expire()
        self.book.assembly_action(self.key, 20, 'wait', 1)
        self.book.clean(self.key)
        self.blocked()
        self.assertTrue(self.book.assembly_receipt(self.key, 1, 'due', None, 'sending'))
        self.blocked()
        self.assertTrue(self.book.assembly_receipt(self.key, 1, 'due', 'sending', 'sent', message=30))
        return self.book.get(self.key)

    async def test_due_rebinds_both_ids_without_reposting_or_rementioning(self):
        from features.plan_assembly_delivery import _text
        p = self.sent_assembly()
        before = self.file.read_bytes()
        result = self.inspect()
        self.assertTrue(result['resumable_scheduled'])
        guard.require_idle(result, preserve_instant=True)
        for case in ('same', 'stale', 'wrong_source', 'wrong_assembly'):
            with self.subTest(case=case):
                cog, bot = self.boot()
                bot.user.id = 9
                channel = Mock(id=p['channel'], send=AsyncMock())
                guild = Mock(id=p['guild'])
                source = Mock(id=p['message'], channel=channel, guild=guild)
                source.author.id = 10 if case == 'wrong_source' else 9
                notice = Mock(id=30, channel=channel, guild=guild, edit=AsyncMock())
                notice.author.id = 10 if case == 'wrong_assembly' else 9
                notice.content = _text(p, 'waiting') + (' <@20>' if case == 'stale' else '')
                view = squad_plans.AssemblyView(cog, p)
                notice.components = [Mock(to_dict=Mock(return_value=d)) for d in view.to_components()]
                channel.fetch_message = AsyncMock(side_effect={11: source, 30: notice}.__getitem__)
                with patch.object(cog.tick, 'start'):
                    await cog.cog_load()
                with patch.object(cog.assembly_delivery, '_channel', AsyncMock(return_value=channel)):
                    await cog.tick()
                    await cog.tick()
                self.assertEqual([c.kwargs.get('message_id') for c in bot.add_view.call_args_list], [None, 11, 30])
                channel.send.assert_not_awaited()
                source.edit.assert_not_called()
                if case in ('same', 'wrong_assembly'):
                    notice.edit.assert_not_awaited()
                else:
                    notice.edit.assert_awaited_once()
                    data = notice.edit.await_args.kwargs
                    self.assertNotIn('<@', data['content'])
                    self.assertFalse(data['allowed_mentions'].users)
                    if case == 'wrong_source':
                        from features.plan_assembly_delivery import CLOSED_TEXT
                        self.assertEqual(data['content'], CLOSED_TEXT)
                        self.assertNotIsInstance(data['view'], squad_plans.AssemblyView)
                self.assertEqual(cog.book.get(self.key), p)
                self.assertEqual(before, self.file.read_bytes())

    def test_due_hold_unsafe_or_duplicate_receipts_and_time_edges(self):
        p = self.sent_assembly()
        a = p['assembly']
        before = self.file.read_bytes()
        for when in (p['start'] + 300, p['start'] + 7200 - guard.SCHEDULED_MARGIN):
            with patch.object(guard.time, 'time', return_value=when):
                self.blocked()
        for receipt in ({}, dict(state='unknown'), dict(state='sent', message=123),
                        dict(state='sent', message=30, extra=True), dict(state='sent', message=11)):
            self.file.write_bytes(before)
            self.change(assembly=dict(a, due=receipt))
            self.blocked()
        self.file.write_bytes(before)
        self.book.assembly_action(self.key, 20, 'nudge', 1)
        self.book.clean(self.key)
        self.blocked()

    def test_converted_interest_is_one_card_not_a_permanent_collision(self):
        from features.squad_plans import tonight_end
        now = tonight_end(self.now) - 7200
        self.book.clock = lambda: now
        row, _ = self.book.begin_interest(guild=2, channel=3, owner=7, prompt=8, game='FC')
        key = row['id']
        self.book.publish_interest(key, 24)
        row = self.book.respond_interest(key, 9, join=True)
        self.book.reserve_interest_plan(key, 7, row['revision'],
                                        dict(start=now+1800, party=1, capacity=3, mode='Duo'))
        self.book.finish_interest_plan(key)
        self.book.act(key, 7, 'cancel')
        self.book.clean(key)
        guard.require_idle(self.inspect(), preserve_instant=True)
        real = json.loads(self.file.read_bytes())
        for field in ('guild', 'channel', 'owner', 'message'):
            stale = json.loads(json.dumps(real))
            stale['interests'][key][field] = 55
            self.file.write_text(json.dumps(stale))
            self.blocked()
        self.file.write_text(json.dumps(real))
        self.change(message=24)
        self.blocked()

    def test_history_must_also_be_loadable_on_restart(self):
        old = self.create(21, 22)
        self.book.act(old, 21, 'cancel')
        self.book.clean(old)
        guard.require_idle(self.inspect(), preserve_instant=True)
        before = self.file.read_bytes()
        for field in ('message', 'capacity', 'dirty'):
            with self.subTest(field=field):
                book = json.loads(before)
                del book['plans'][old][field]
                self.file.write_text(json.dumps(book))
                self.blocked()

    def test_interest_expiry_before_restart_stops_even_if_roster_is_stable(self):
        from features.squad_plans import tonight_end
        cutoff = tonight_end(self.now)
        self.book.clock = lambda: cutoff - 3600
        item, _ = self.book.begin_interest(guild=2, channel=3, owner=7, prompt=8, game='FC')
        self.book.publish_interest(item['id'], 24)
        self.change(start=cutoff + 7200, created_at=cutoff-3600)
        with patch.object(guard.time, 'time', return_value=cutoff-1801):
            guard.require_idle(self.inspect(), preserve_instant=True)
        for now in (cutoff-1800, cutoff-4, cutoff+1):
            with patch.object(guard.time, 'time', return_value=now):
                self.blocked()

    def test_clock_rechecked_without_changes(self):
        boundary = self.book.get(self.key)['start'] - guard.SCHEDULED_MARGIN
        with patch.object(guard.time, 'time', return_value=boundary-1):
            result = self.inspect()
            guard.require_idle(result, preserve_instant=True)
        with patch.object(guard.time, 'time', return_value=boundary):
            self.assertEqual(self.inspect()['plan_snapshot'], result['plan_snapshot'])
            self.blocked()

    def run_inline(self, *args):
        env = dict(DRINK_DATA_DIR=str(self.root), PATH=os.environ['PATH'], APP_COMMIT='b'*40,
                   PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE='1')
        return subprocess.run([sys.executable, *args], cwd=self.root, env=env,
                              capture_output=True, text=True, timeout=20)

    async def test_backup_cutover_restart_card_and_consent(self):
        self.join()
        before = self.file.read_bytes()
        p = self.book.get(self.key)
        (self.root / 'inspect_round_readiness.py').write_text(SOURCE)
        for name in ('verify_community_runtime', 'verify_news_category_state'):
            (self.root / (name + '.py')).write_text('pass')
        report = self.run_inline('-c', SOURCE, '--report-plans')
        state = json.loads(report.stdout)
        self.assertTrue(state['resumable_scheduled'])
        self.assertFalse(state['deployment_approved'])
        self.assertNotIn('plan_snapshot', state)
        first = self.run_inline(*shlex.split(command(self.root, record_plans=True))[1:])
        self.assertEqual(first.returncode, 0, first.stderr)
        backup = self.run_inline('-c', (ROOT/'scripts/backup_runtime.py').read_text(), 'b'*40)
        self.assertEqual(backup.returncode, 0, backup.stderr)
        digest = compare(first.stdout, backup.stdout)
        self.assertEqual(scheduled_check(first.stdout, digest), digest)
        for bad in ('', first.stdout*2, first.stdout.replace('scheduled_check=', 'missing='),
                    first.stdout.replace('scheduled_check='+digest, 'scheduled_check='+'1'*64)):
            with self.assertRaises(ValueError):
                compare(bad, backup.stdout)
        def cutover():
            return self.run_inline('-c', SOURCE, '--require-idle', '--match-plans', digest)
        self.assertEqual(cutover().returncode, 0)
        copy = next(self.root.glob('release_backups/*/stores/squad_plans.json'))
        self.assertEqual(PlanBook(copy).get(self.key), p)
        bot = Mock()
        with patch.object(squad_plans, 'DATA_DIR', self.root):
            cog = squad_plans.SquadPlans(bot)
        with patch.object(cog.tick, 'start'):
            await cog.cog_load()
        await cog.tick()
        self.assertEqual([c.kwargs.get('message_id') for c in bot.add_view.call_args_list], [None, 11])
        self.assertEqual(cog.book.get(self.key), p)
        self.assertEqual(before, self.file.read_bytes())
        bot.get_channel.assert_not_called()
        # Consent can change even without an RSVP revision bump.
        self.book.act(self.key, 20, 'join_only', generation=1)
        self.assertEqual(self.book.get(self.key)['revision'], p['revision'])
        self.assertNotEqual(cutover().returncode, 0)
