import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from scripts.inspect_round_readiness import inspect, require_idle, inspect_legacy_activity

class Readiness(unittest.TestCase):
    def test_pre_migration_read_only_unknown_receipt_and_no_member_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);dbpath=root/'community_stats.sqlite3'
            with sqlite3.connect(dbpath) as db:
                db.executescript('CREATE TABLE squad_interest_delivery(session_id TEXT,users TEXT,state TEXT); CREATE TABLE squad_ended_sessions(session_id TEXT); CREATE TABLE squad_card_posts(state TEXT);')
                db.execute('INSERT INTO squad_interest_delivery VALUES(?,?,?)',('s','[987654321098765432]','pending'))
            (root/'squad_plans.json').write_text(json.dumps({'plans':{'a':{'status':'open'}}}))
            (root/'squad_cards.json').write_text(json.dumps({'sessions':{'a':{'id':'s'}}}))
            before={p.name:p.read_bytes() for p in root.iterdir()}
            result=inspect(root,{})
            self.assertTrue(result['unclassified_active_receipts_present'])
            self.assertTrue(result['persisted_active_voice_sessions_present'])
            with self.assertRaises(ValueError):require_idle(result)
            self.assertFalse(result['deployment_approved'])
            self.assertFalse(result['plan_event_unresolved_present'])
            self.assertFalse(result['host_notice_unresolved_present'])
            self.assertNotIn('987654321098765432',json.dumps(result))
            self.assertEqual(before,{p.name:p.read_bytes() for p in root.iterdir()})
            with sqlite3.connect(dbpath) as db:
                db.execute("ALTER TABLE squad_interest_delivery ADD COLUMN origins TEXT DEFAULT '{}'")
                db.execute('UPDATE squad_interest_delivery SET origins=?',(json.dumps({'987654321098765432':{'game':True,'plan':False}}),))
            self.assertFalse(inspect(root,{})['unclassified_active_receipts_present'])

    def test_missing_store_is_not_created_or_reported_idle(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):inspect(Path(tmp),{})
            self.assertEqual(list(Path(tmp).iterdir()),[])

    def test_idle_gate_rejects_missing_unknown_and_every_inflight_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with sqlite3.connect(root/'community_stats.sqlite3') as db:
                db.executescript('CREATE TABLE squad_interest_delivery(session_id TEXT,users TEXT,state TEXT); CREATE TABLE squad_ended_sessions(session_id TEXT); CREATE TABLE squad_card_posts(state TEXT);')
            (root/'squad_plans.json').write_text('{"plans":{}}')
            (root/'squad_cards.json').write_text('{"sessions":{}}')
            result=inspect(root,{})
            require_idle(result)
            for key,value in result.items():
                if key.endswith('_present'):
                    for unsafe in (True,None,'false'):
                        with self.subTest(key=key,unsafe=unsafe), self.assertRaises(ValueError):
                            require_idle(dict(result,**{key:unsafe}))
                    missing=dict(result);del missing[key]
                    with self.assertRaises(ValueError):require_idle(missing)
            with self.assertRaises(ValueError):require_idle({})

    def test_event_unknown_and_queued_host_notice_hold_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with sqlite3.connect(root/'community_stats.sqlite3') as db:
                db.executescript('CREATE TABLE squad_interest_delivery(session_id TEXT,users TEXT,state TEXT); CREATE TABLE squad_ended_sessions(session_id TEXT); CREATE TABLE squad_card_posts(state TEXT);')
            (root/'squad_plans.json').write_text(json.dumps({'plans':{'a':{'status':'ended',
                'assembly': {'due': {'state': 'unknown'}},
                'delivery':{'event':{'state':'unknown'},'notices':[{'state':'queued'}]}}}}))
            (root/'squad_cards.json').write_text('{"sessions":{}}')
            before={p.name:p.read_bytes() for p in root.iterdir()}
            result=inspect(root,{})
            with self.assertRaises(ValueError):require_idle(result)
            self.assertTrue(result['plan_event_unresolved_present'])
            self.assertTrue(result['host_notice_unresolved_present'])
            self.assertTrue(result['assembly_delivery_unresolved_present'])
            self.assertEqual(before,{p.name:p.read_bytes() for p in root.iterdir()})
            for assembly in ({'retired': [101]}, {'unresolved': [{'generation': 1, 'kind': 'due', 'state': 'unknown'}]}):
                (root/'squad_plans.json').write_text(json.dumps({'plans': {'a': {'status': 'cancelled', 'assembly': assembly}}}))
                with self.assertRaisesRegex(ValueError, 'assembly_delivery_unresolved'):
                    require_idle(inspect(root, {}))


class LegacyActivityRetirement(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'data'
        self.root.mkdir()
        self.app = Path(self.tmp.name) / 'app'
        (self.app / 'cogs').mkdir(parents=True)
        self.cog = self.app / 'cogs' / 'activity_reminder.py'
        self.cog.write_text('# Synthetic previous image marker; never executed.')
        self.store = self.root / 'activity_reminders.json'
        with sqlite3.connect(self.root / 'community_stats.sqlite3') as db:
            db.executescript('CREATE TABLE squad_interest_delivery(session_id TEXT,users TEXT,state TEXT); CREATE TABLE squad_ended_sessions(session_id TEXT); CREATE TABLE squad_card_posts(state TEXT);')
        (self.root / 'squad_plans.json').write_text('{"plans":{}}')
        (self.root / 'squad_cards.json').write_text('{"sessions":{}}')

    def snapshot(self):
        return {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob('*') if p.is_file()}

    def read(self, env=None):
        return inspect(self.root, {} if env is None else env, app_root=self.app)

    def test_zero_records_and_slots_pass_read_only_with_archival_sent_cache(self):
        self.store.write_text(json.dumps({'activities': [], 'sent_cache': {'private-old-id': 'sent'}}))
        before = self.snapshot()
        result = self.read()
        require_idle(result)
        self.assertEqual(result['legacy_activity_state'], 'checked_read_only')
        self.assertEqual(result['legacy_activity_records'], 0)
        self.assertEqual(result['legacy_activity_slots'], 0)
        self.assertNotIn('private-old-id', json.dumps(result))
        self.assertEqual(before, self.snapshot())
        for key in ('legacy_activity_records', 'legacy_activity_slots'):
            for value in (None, False, '0', -1, 1):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    require_idle(dict(result, **{key: value}))
            missing = dict(result)
            del missing[key]
            with self.assertRaises(ValueError):
                require_idle(missing)
        for value in (None, '', 'unknown'):
            with self.assertRaises(ValueError):
                require_idle(dict(result, legacy_activity_state=value))

    def test_nonzero_records_even_without_slots_hold_and_never_print_details(self):
        for schedules in ([], [{'weekdays': [1], 'time_hhmm': '20:00'}]):
            with self.subTest(schedules=schedules):
                self.store.write_text(json.dumps({'activities': [{'id': 'private-id', 'name': 'private-name', 'schedules': schedules}], 'sent_cache': {}}))
                before = self.snapshot()
                result = self.read()
                self.assertEqual(result['legacy_activity_records'], 1)
                self.assertEqual(result['legacy_activity_slots'], len(schedules))
                with self.assertRaisesRegex(ValueError, 'legacy_activity_records'):
                    require_idle(result)
                self.assertNotIn('private-', json.dumps(result))
                self.assertEqual(before, self.snapshot())

    def test_missing_malformed_or_unreadable_old_store_never_means_empty(self):
        from unittest.mock import patch
        with self.assertRaises(FileNotFoundError):
            self.read()
        for content in ('broken', '[]', '{}', '{"activities":{},"sent_cache":{}}',
                        '{"activities":[],"sent_cache":[]}',
                        '{"activities":[{}],"sent_cache":{}}',
                        '{"activities":[{"schedules":{}}],"sent_cache":{}}',
                        '{"activities":[{"schedules":[null]}],"sent_cache":{}}'):
            with self.subTest(content=content):
                self.store.write_text(content)
                before = self.snapshot()
                with self.assertRaises(ValueError):
                    self.read()
                self.assertEqual(before, self.snapshot())
        self.store.write_text('{"activities":[],"sent_cache":{}}')
        with patch.object(Path, 'read_text', side_effect=PermissionError('synthetic denied')):
            with self.assertRaises(PermissionError):
                self.read()

    def test_override_is_respected_and_escape_or_unknown_image_is_blocked(self):
        override = self.root / 'other.json'
        override.write_text('{"activities":[],"sent_cache":{}}')
        require_idle(self.read({'ACTIVITY_REMINDER_PATH': str(override)}))
        outside = Path(self.tmp.name) / 'outside.json'
        outside.write_text(override.read_text())
        with self.assertRaises(ValueError):
            self.read({'ACTIVITY_REMINDER_PATH': str(outside)})
        with self.assertRaises(FileNotFoundError):
            inspect_legacy_activity(self.root, {}, self.app / 'missing')
        self.cog.unlink()
        self.cog.symlink_to(self.app / 'missing.py')
        with self.assertRaises(ValueError):
            self.read()

    def test_retired_image_never_opens_archival_store_or_requires_it(self):
        from unittest.mock import patch
        self.cog.unlink()
        for content in (None, 'invalid archival bytes', '{"activities":[{"schedules":[{}]}],"sent_cache":{}}'):
            with self.subTest(content=content):
                if content is not None:
                    self.store.write_text(content)
                before = self.snapshot()
                # Pure retirement inspection must make no data reads at all.
                with patch.object(Path, 'read_text', side_effect=AssertionError('archive opened')):
                    self.assertEqual(inspect_legacy_activity(self.root, {}, self.app), {'legacy_activity_state': 'retired'})
                result = self.read()
                require_idle(result)
                self.assertEqual(result['legacy_activity_state'], 'retired')
                self.assertNotIn('legacy_activity_records', result)
                self.assertEqual(before, self.snapshot())

    def test_inline_deployment_entry_point_checks_running_cwd_without_file(self):
        script = (Path(__file__).resolve().parents[1] / 'scripts' / 'inspect_round_readiness.py').read_text()
        self.store.write_text('{"activities":[],"sent_cache":{}}')
        def run():
            return subprocess.run([sys.executable, '-c', script, '--require-idle'],
                                  cwd=self.app, env={'DRINK_DATA_DIR': str(self.root)},
                                  capture_output=True, text=True, timeout=10)
        passed = run()
        self.assertEqual(passed.returncode, 0, passed.stderr)
        self.assertEqual(json.loads(passed.stdout)['legacy_activity_records'], 0)
        self.store.write_text('{"activities":[{"schedules":[]}],"sent_cache":{}}')
        held = run()
        self.assertNotEqual(held.returncode, 0)
        self.assertIn('legacy_activity_records', held.stderr)
        self.store.unlink()
        missing = run()
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn('Readiness inspection unavailable', missing.stderr)
        self.cog.unlink()
        retired = run()
        self.assertEqual(retired.returncode, 0, retired.stderr)
        self.assertEqual(json.loads(retired.stdout)['legacy_activity_state'], 'retired')
