"""Replay production preflight, verified backup and second check on a private fixture."""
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

from features.plan_delivery import options
from features.squad_plans import PlanBook
from scripts.inspect_round_readiness import inspect, require_idle, quiet_instant
from scripts.preflight_release import command, compare


ROOT = Path(__file__).resolve().parents[1]


class QuietRecruitment(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.path / "cogs").mkdir()
        self.env = {"DRINK_DATA_DIR": str(self.path), "PATH": os.environ["PATH"],
                    "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
        self.file = self.path / "squad_plans.json"
        self.now = int(time.time())
        self.book = PlanBook(self.file, clock=lambda: self.now - 600)
        p = self.book.create(guild=2, channel=3, owner=900000000000000123, game="TFT",
            mode="Duo", start=self.now - 600, party=1, capacity=2, instant=True,
            delivery_options=options(1, 2, instant=True))
        self.key = p["id"]
        self.book.publish(self.key, 4)
        self.p = self.book.get(self.key)
        (self.path / "squad_cards.json").write_text('{"sessions":{}}')
        with sqlite3.connect(self.path / "community_stats.sqlite3") as db:
            db.executescript("CREATE TABLE squad_interest_delivery(session_id TEXT,users TEXT,state TEXT);"
                             "CREATE TABLE squad_ended_sessions(session_id TEXT); CREATE TABLE squad_card_posts(state TEXT);")

    def read(self):
        return inspect(self.path, {}, app_root=self.path, snapshot=True)

    def test_strict_default_and_other_guards(self):
        before = self.file.read_bytes()
        result = self.read()
        self.assertTrue(result["active_plans_present"])
        with self.assertRaises(ValueError):
            require_idle(result)
        require_idle(result, preserve_instant=True)
        for key in result:
            if key.endswith("_present") and key != "active_plans_present":
                with self.subTest(key=key), self.assertRaises(ValueError):
                    require_idle({**result, key: True}, preserve_instant=True)
        for unsafe in (None, 1, False, "true"):
            with self.assertRaises(ValueError):
                require_idle(dict(result, resumable_instant_only=unsafe), preserve_instant=True)
        self.assertEqual(self.file.read_bytes(), before)

    def test_quiet_window_and_no_interaction(self):
        self.assertTrue(quiet_instant(self.key, self.p, self.now))
        for age in (-1, 299, 6*3600-300, 6*3600):
            self.assertFalse(quiet_instant(self.key, self.p, self.p["start"] + age))
        d = self.p["delivery"]
        for changes in [dict(instant=False), dict(status="open"), dict(status="live"),
                        dict(status="gathering"), dict(message=None), dict(dirty=True), dict(revision=1),
                        dict(party=2), dict(assembly={}), dict(voice=9), dict(session="s"),
                        dict(voice_attempt=True), dict(analytics_test=True), dict(future=1),
                        dict(delivery=dict(d, seen=[5])), dict(delivery=dict(d, notices=[{}])),
                        dict(delivery=dict(d, event={"state":"linked"})),
                        *[{k:[5]} for k in ("members","reminders","withdrawn","unconfirmed","late")]]:
            with self.subTest(changes=changes):
                self.assertFalse(quiet_instant(self.key, {**self.p, **changes}, self.now))
        p = self.book.create(guild=2, channel=3, owner=7, game="FC", mode="Clubs",
                             start=self.now+3600, party=1, capacity=2)
        self.book.publish(p["id"], 8)
        with self.assertRaises(ValueError):
            require_idle(self.read(), preserve_instant=True)

    def test_pending_interest_during_quiet_card(self):
        self.book.clock = lambda: 1700000000  # A fixed time well before the nightly cutoff.
        item, _ = self.book.begin_interest(guild=2, channel=3, owner=6, prompt=5, game="FC")
        key = item["id"]
        def held():
            result = self.read()
            self.assertTrue(result["plan_posting_or_voice_attempt_present"])
            with self.assertRaises(ValueError):
                require_idle(result, preserve_instant=True)
        held()
        self.book.publish_interest(key, 99)
        require_idle(self.read(), preserve_instant=True)
        response = self.book.respond_interest(key, 7, join=True)
        held()
        self.book.clean_interest(key, response["revision"])
        self.book.reserve_interest_plan(key, 6, response["revision"],
            dict(mode="Clubs", start=self.book.clock()+600, party=1, capacity=3))
        held()
        record = json.loads(self.file.read_text())
        record["interests"][key] = {"status": "future", "dirty": False}
        self.file.write_text(json.dumps(record))
        held()

    def test_cli_restore_and_racing_signup(self):
        def run(*args):
            return subprocess.run([sys.executable,*args], cwd=self.path, env=self.env, text=True, capture_output=True)
        source = (ROOT / "scripts/inspect_round_readiness.py").read_text()
        (self.path / "inspect_round_readiness.py").write_text(source)
        for name in ("verify_community_runtime", "verify_news_category_state"):
            (self.path / (name + ".py")).write_text("print(123)")
        first = run(*shlex.split(command(self.path, record_plans=True))[1:])
        self.assertEqual(first.returncode, 0, first.stderr)
        backup = run("-c", (ROOT/"scripts/backup_runtime.py").read_text(), "b"*40)
        self.assertEqual(backup.returncode, 0, backup.stderr)
        digest = compare(first.stdout, backup.stdout)
        def cutover():
            return run("-c",source,"--require-idle","--match-plans",digest)
        self.assertEqual(cutover().returncode, 0)
        self.assertNotIn(str(self.p["owner"]), first.stdout + backup.stdout)
        restored = PlanBook(next(self.path.glob("release_backups/*/stores/squad_plans.json")))
        self.assertEqual(restored.get(self.key), self.p)
        for bad in ("", first.stdout*2, "checked_plans="+"z"*64, first.stdout.replace(digest, "0"*64)):
            with self.assertRaises(ValueError):
                compare(first.stdout, bad)
        self.book.act(self.key, 5, "join")
        self.assertNotEqual(cutover().returncode, 0)
        self.assertEqual(PlanBook(self.file).get(self.key)["members"], [5])
        with self.assertRaises(ValueError):
            require_idle(self.read(), preserve_instant=True)
