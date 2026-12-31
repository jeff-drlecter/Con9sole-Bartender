"""Isolated lifecycle and real release-backup boundary for private Helper cases."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from core.contact_inbox import CaseStore, FILENAME, Inbox, MAX_AGE
from core.sqlite_storage import connect_sqlite
from scripts.backup_runtime import backup, verified_backup_bytes

BODY = 'Private-Case-Synthetic-DO-NOT-COPY'
SENDER = 98765432101234567
START = 1900000000


class InboxLife(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = self.enterContext(patch('core.contact_inbox.time.time', return_value=START))
        self.box = await self.restart()
        await self.box.put(101, SENDER, '求助', BODY, START)

    async def restart(self):
        if hasattr(self, 'box'):
            self.box.shutdown()
        self.box = Inbox(self.root)
        self.addCleanup(self.box.shutdown)
        await self.box.start()
        return self.box

    async def test_restart_preserves_original_deadline_and_cleans_without_read(self):
        self.now.return_value += MAX_AGE - 10
        await self.restart()
        self.assertEqual(await self.box.read(101), (SENDER, '求助', BODY))
        gap = self.box.timers[101].when() - asyncio.get_running_loop().time()
        self.assertTrue(8 < gap <= 10)
        self.now.return_value += 10
        await self.restart()
        self.assertFalse(self.box.timers)
        self.assertIsNone(await self.box.read(101))
        self.assertNotIn(BODY.encode(), (self.root / FILENAME).read_bytes())

    async def test_delete_error_never_reports_closed_and_expiry_still_blocks_reads(self):
        with patch.object(self.box.store, 'clear', side_effect=sqlite3.OperationalError()):
            with self.assertRaises(sqlite3.OperationalError):
                await self.box.clear(101)
            self.assertIn(101, self.box.timers)
            self.now.return_value += MAX_AGE
            await self.box.expire(101)
            self.assertIn(101, self.box.timers)
            self.assertIsNone(self.box.store.read(101))
        await self.box.expire(101)
        self.assertNotIn(101, self.box.timers)

    async def test_disabled_dashboard_still_expires_due_cases(self):
        from cogs.helper_sandbox import HelperSandbox
        self.box.shutdown()
        self.now.return_value = START + MAX_AGE
        with patch('cogs.helper_sandbox.DATA_DIR', self.root), patch.dict(os.environ, HELPER_SANDBOX='0'):
            cog = HelperSandbox(None)
            await cog.cog_load()
            self.addAsyncCleanup(cog.cog_unload)
            self.assertIsNone(cog.notice)
            self.assertFalse(cog.inbox.timers)
            self.assertNotIn(BODY.encode(), (self.root / FILENAME).read_bytes())

    async def test_second_case_keeps_independent_deadline(self):
        self.now.return_value += 600
        await self.box.put(102, SENDER, '建議', 'Second', self.now.return_value)
        self.now.return_value = START + MAX_AGE
        await self.restart()
        self.assertIsNone(await self.box.read(101))
        self.assertEqual((await self.box.read(102))[2], 'Second')
        await self.box.clear(102)
        await self.restart()
        self.assertFalse(self.box.timers)


class ReleaseBoundary(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = CaseStore(self.root)
        self.store.start()
        self.store.put(101, SENDER, '求助', BODY, START)
        self.snapshots = self.root/'release_backups'

    def check_private(self):
        for path in self.snapshots.rglob('*'):
            if path.is_file():
                raw = path.read_bytes()
                for needle in (BODY.encode(), SENDER.to_bytes(8, 'big'), str(SENDER).encode()):
                    self.assertNotIn(needle, raw)

    def test_standalone_production_backup_command_and_restore(self):
        self.assertEqual(self.store.path.stat().st_mode & 0o777, 0o600)
        other = self.root / 'regular.sqlite3'
        with connect_sqlite(other) as db:
            db.execute('CREATE TABLE normal (n TEXT)')
            db.execute("INSERT INTO normal VALUES ('preserve')")
        script = (Path(__file__).resolve().parents[1]/'scripts/backup_runtime.py').read_text()
        out = subprocess.run([sys.executable, '-I', '-c', script, 'a'*40,
                              '--prune-if-needed', '--maintain-reserve'],
                             cwd=self.root, env={'DRINK_DATA_DIR': str(self.root)},
                             capture_output=True, text=True, check=True)
        self.assertNotIn(BODY, out.stdout+out.stderr)
        summary = json.loads(out.stdout.splitlines()[-1])
        self.assertEqual(summary['restore_check'], 'passed')
        folder = self.snapshots / summary['backup_id']
        self.assertGreater(verified_backup_bytes(folder), 0)
        self.check_private()
        with connect_sqlite(folder/'stores'/other.name) as db:
            self.assertEqual(db.execute('SELECT * FROM normal').fetchall(), [('preserve',)])
        with connect_sqlite(folder/'stores'/FILENAME) as db:
            self.assertEqual(db.execute('SELECT * FROM private_helper_case_v1').fetchall(), [])
        self.assertIn(BODY.encode(), self.store.path.read_bytes())

    def test_partial_backup_has_no_case_pages(self):
        (self.root/'z-failure.json').write_text('{')
        with self.assertRaises(RuntimeError):
            backup(self.root, 'a'*40, environ={})
        self.assertFalse(list(self.snapshots.rglob('manifest.json')))
        self.assertTrue(list(self.snapshots.rglob(FILENAME)))
        self.check_private()

    def test_schema_drift_and_renamed_store_block_release(self):
        with connect_sqlite(self.store.path) as db:
            db.execute('CREATE TABLE unexpected (k TEXT)')
        with self.assertRaises(RuntimeError):
            backup(self.root, 'b'*40, environ={})
        self.store.path.rename(self.root/'elsewhere.db')
        with self.assertRaises(RuntimeError):
            backup(self.root, 'c'*40, environ={})
        self.check_private()

    def test_hardlinks_and_extra_copies_rejected(self):
        alias = self.root/'alias'
        os.link(self.store.path, alias)
        with self.assertRaises(ValueError):
            backup(self.root, 'd'*40, environ={})
        alias.unlink()
        shutil.copyfile(self.store.path, self.root/(FILENAME+'.bak'))
        with self.assertRaises(ValueError):
            backup(self.root, 'e'*40, environ={})
        self.check_private()
