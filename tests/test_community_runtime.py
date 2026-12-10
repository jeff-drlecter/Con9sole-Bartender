import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from scripts.verify_community_runtime import verify, read_db, GUILD


class RuntimeTests(unittest.TestCase):
    def test_read_only_inventory_does_not_create_missing_stores(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            result=verify(root,{'RSS_DIGEST_CONFIG':str(root/'missing')},clock=lambda: 100)
            self.assertEqual(result['outcome_store'],'unavailable')
            self.assertEqual(list(root.iterdir()),[])

    def test_policy_allowlist_never_outputs_private_settings_or_event_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with sqlite3.connect(root/'community_levels.sqlite3') as db:
                db.execute('CREATE TABLE settings(guild INTEGER,value TEXT)')
                db.execute('INSERT INTO settings VALUES(?,?)',(GUILD,json.dumps(dict(mode='active',activity_daily_cap=0,private='SECRET',member=987654321))))
            (root/'squad_plans.json').write_text(json.dumps(dict(plans={'a':dict(start=1,owner=987654321,game='PRIVATE GAME')})))
            before={p.name:p.read_bytes() for p in root.iterdir()}
            result=verify(root,{'RSS_DIGEST_CONFIG':str(root/'missing'),'DISCORD_TOKEN':'SECRET'},clock=lambda: 100)
            output=json.dumps(result)
            self.assertNotIn('SECRET',output)
            self.assertNotIn('987654321',output)
            self.assertNotIn('PRIVATE GAME',output)
            self.assertEqual(result['stored_exp_policy']['activity_daily_cap'],0)
            self.assertEqual(before,{p.name:p.read_bytes() for p in root.iterdir()})

    def test_heartbeat_committed_during_check_and_strict_freshness_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / 'community_outcomes.sqlite3'
            with sqlite3.connect(path) as db:
                db.executescript("""CREATE TABLE outcome_sessions (id);
                    CREATE TABLE outcome_attendance (id);
                    CREATE TABLE outcome_coplay (id);
                    CREATE TABLE outcome_meta (key, stamp);
                    INSERT INTO outcome_meta VALUES ('coplay_since', 99);
                    CREATE TABLE outcome_observer_runs (last_success);""")
            env = {'RSS_DIGEST_CONFIG': str(root/'missing')}
            wall = [100.]
            def read_after_commit(target, queries):
                if any('MAX(last_success)' in query for query, _ in queries):
                    wall[0] += 1
                    with sqlite3.connect(path) as db:
                        db.execute("INSERT INTO outcome_observer_runs VALUES (?)", (wall[0],))
                return read_db(target, queries)

            with patch('scripts.verify_community_runtime.read_db', side_effect=read_after_commit):
                result = verify(root, env, clock=lambda: wall[0])
            self.assertEqual(result['outcome_observer'], 'recent')
            for checked_at, recent in ((100.99, False), (101, True), (220.99, True), (221, False)):
                with self.subTest(checked_at=checked_at):
                    result = verify(root, env, clock=lambda: checked_at)
                    self.assertEqual(result['outcome_observer'] == 'recent', recent)
            with sqlite3.connect(path) as db:
                db.execute('DELETE FROM outcome_observer_runs')
            self.assertNotEqual(verify(root, env, clock=lambda: 102)['outcome_observer'], 'recent')
