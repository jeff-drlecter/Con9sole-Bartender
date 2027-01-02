"""Synthetic keys, independent Python processes and real one-shot storage."""
import asyncio
from contextlib import closing, contextmanager
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from unittest.mock import patch

from scripts import voice_observation_authority as auth
from scripts.voice_observation import Finding, Observer
from test_voice_observation import ObservationFixture


def inputs(plan):
    env = dict(GITHUB_REPOSITORY=auth.REPO, GITHUB_REF='refs/heads/main', GITHUB_REF_PROTECTED='true',
               GITHUB_WORKFLOW_REF=auth._WORKFLOW, GITHUB_EVENT_NAME='push', GITHUB_SHA='b'*40,
               GITHUB_WORKFLOW_SHA='b'*40, REQUEST='ordinary', GITHUB_RUN_ID='123',
               GITHUB_RUN_ATTEMPT='2', MACHINE='abc', IMAGE='registry.fly.io/con9sole-bartender:git-'+'a'*40)
    holder = dict(phase='held', claim='abcdefff-1234-4000-a000-aaaaaaaaaaaa',
                  candidate='c'*40, ticket='C9-1', owner='Operator', pr=1)
    lock = dict(holder=holder, latest=holder, scope='work', actor='Operator', state='held', missing=[])
    gates = dict(approval_current=True, merge_tree_matches=True, ci_success=True, review_passed=True,
                 admin_premerge=True, admin_prerelease=True, readiness=True, cost=True, rollback=True)
    return auth.Evidence(env, lock, 'a'*40, 'c'*40, 'c'*40, 555, 'c'*40, 'review-1', 'd'*32, plan, gates)


# Children receive only public verification material and the signed test receipt.
# They never call the signer, generate another permit or initialise storage.
_CHILD = """
import os, json, sys
from pathlib import Path
sys.path.insert(0, 'tests')
import test_voice_observation_authority as fixture
from scripts import voice_observation_authority as auth
root = Path(sys.argv[1])
key, plan, issued, signature = json.loads((root/'input.json').read_text())
auth._INSTALLATION = auth.Installation(key, root/'use.sqlite3', 'e'*32)
permit = auth.Permit('f'*32, issued, issued+120, bytes.fromhex(signature))
source = fixture.inputs(plan)
print('ready', flush=True)
assert sys.stdin.readline().strip() == 'start'
try:
    auth.Admission(permit, lambda: source).begin()
except (ValueError, fixture.sqlite3.Error):
    sys.exit(9)
if sys.argv[2] == 'crash':
    os._exit(31)
"""


class BindingTests(ObservationFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        folder = self.root / 'authority'
        folder.mkdir(mode=0o700)
        self.key = folder / 'fixture'
        subprocess.run(['/usr/bin/ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(self.key)],
                       check=True, timeout=5, env={'LC_ALL': 'C'})
        public = ' '.join(self.key.with_suffix('.pub').read_text().split()[:2])
        self.install = auth.Installation(public, folder / 'use.sqlite3', 'e'*32)
        self.enterContext(patch.object(auth, '_INSTALLATION', self.install))
        self.store = self.install.store
        self.store.touch(mode=0o600)
        with closing(sqlite3.connect(self.store)) as db:
            db.execute(auth._SCHEMA)
            db.execute(auth._GENERATION)
            db.execute('INSERT INTO generation VALUES (?)', (self.install.generation,))
            db.commit()
        self.evidence = inputs(self.inspect()['plan_snapshot'])
        stamp = int(time.time())
        self.permit = self.sign(auth.Permit('f'*32, stamp, stamp+120, b''))

    def sign(self, permit):
        payload = auth._payload(self.install, permit, self.evidence)
        proof = subprocess.run(['/usr/bin/ssh-keygen', '-Y', 'sign', '-n', auth._NAMESPACE, '-f', str(self.key)],
                               input=payload, capture_output=True, check=True, timeout=5, env={'LC_ALL': 'C'})
        return replace(permit, signature=proof.stdout)

    def readback(self):
        return self.live.guild.get_member(12), self.evidence

    async def bound(self):
        return await Observer(lambda: self.now).observe(self.permit, self.readback, self.live.monitor, self.cog,
                                        self.inter, self.inspect, self.backup, self.report, admin=self.admin)

    def used(self):
        with closing(sqlite3.connect(self.store)) as db:
            return db.execute('SELECT count(*) FROM observations').fetchone()[0]

    async def test_signed_real_callback_once_without_click_or_release(self):
        self.assertIs(await self.bound(), Finding.EMPTY_OBSERVED)
        self.assertEqual(self.used(), 1)
        self.assertIs(await self.bound(), Finding.UNKNOWN)
        self.assertEqual(self.live.fetch.await_count, 2)
        self.assertEqual(self.live.query.await_count, 2)
        self.assertIsNone(self.probe.pair)
        self.assertIsNone(self.probe.confirmed)
        self.backup.assert_awaited_once()
        self.report.assert_awaited_once()

    async def test_no_installation_wrong_key_changed_or_stale_permit(self):
        with patch.object(auth, '_INSTALLATION', None):
            self.assertIs(await self.bound(), Finding.UNKNOWN)
        other = self.store.parent / 'other'
        subprocess.run(['/usr/bin/ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(other)],
                       check=True, timeout=5, env={'LC_ALL': 'C'})
        wrong = replace(self.install, public_key=' '.join(other.with_suffix('.pub').read_text().split()[:2]))
        with patch.object(auth, '_INSTALLATION', wrong):
            self.assertIs(await self.bound(), Finding.UNKNOWN)
        for change in (dict(signature=b'not a receipt'), dict(approval='a'*32),
                       dict(expires=self.permit.expires + 1)):
            with patch.object(self, 'permit', replace(self.permit, **change)):
                self.assertIs(await self.bound(), Finding.UNKNOWN)
        for offset in (-121, 60):
            issued = self.permit.issued + offset
            proof = self.sign(replace(self.permit, issued=issued, expires=issued+120))
            with patch.object(self, 'permit', proof):
                self.assertIs(await self.bound(), Finding.UNKNOWN)
        self.assertEqual(self.used(), 0)
        self.live.fetch.assert_not_awaited()

    async def test_wrong_release_or_gate_never_starts(self):
        e = self.evidence
        with patch.object(self, 'admin', self.live.guild.get_member(13)):
            self.assertIs(await self.bound(), Finding.UNKNOWN)
        for key, value in [('GITHUB_RUN_ID','124'), ('GITHUB_RUN_ATTEMPT','3'), ('MACHINE','ab1'),
                           ('GITHUB_REF_PROTECTED','false'), ('REQUEST','emergency'),
                           ('GITHUB_WORKFLOW_REF','other'), ('GITHUB_REPOSITORY','other')]:
            with patch.dict(e.runner, {key: value}):
                self.assertIs(await self.bound(), Finding.UNKNOWN)
        for key in e.gates:
            with patch.dict(e.gates, {key: 1}):
                self.assertIs(await self.bound(), Finding.UNKNOWN)
        for change in (dict(scope='lab'), dict(state='uncertain'), dict(actor='Other'), dict(missing=['pending'])):
            with patch.dict(e.lock, change):
                self.assertIs(await self.bound(), Finding.UNKNOWN)
        for change in (dict(pr=2), dict(claim='bbbbbbbb-1234-4000-a000-aaaaaaaaaaaa'), dict(candidate='a'*40)):
            with patch.dict(e.lock['holder'], change):
                self.assertIs(await self.bound(), Finding.UNKNOWN)
        for change in (dict(active='1'*40), dict(head='3'*40), dict(ci_head='a'*40), dict(ci_run=2),
                       dict(review_head='b'*40), dict(review='other'), dict(admin_session='e'*32), dict(plan='2'*64)):
            with patch.object(self, 'evidence', replace(e, **change)):
                self.assertIs(await self.bound(), Finding.UNKNOWN)
        self.assertEqual(self.used(), 0)
        self.backup.assert_not_awaited()
        self.live.fetch.assert_not_awaited()

    async def test_revoked_after_private_report_burns_even_when_approval_returns(self):
        async def revoke(*args):
            reply = await self.page_one(*args)
            self.evidence.gates['approval_current'] = False
            return reply
        self.report.side_effect = revoke
        self.assertIs(await self.bound(), Finding.UNKNOWN)
        self.assertEqual(self.live.fetch.await_count, 1)
        self.evidence.gates['approval_current'] = True
        self.assertIs(await self.bound(), Finding.UNKNOWN)
        self.assertEqual(self.used(), 1)
        self.report.assert_awaited_once()

    async def test_expiry_at_private_report_deadline_is_not_grace(self):
        class Clock:
            monotonic = staticmethod(time.monotonic)
            time = staticmethod(time.time)

        async def expire(*args):
            reply = await self.page_one(*args)
            Clock.time = staticmethod(lambda: self.permit.expires)
            return reply
        self.report.side_effect = expire
        with patch.object(auth, 'time', Clock):
            self.assertIs(await self.bound(), Finding.UNKNOWN)
        self.assertEqual(self.live.fetch.await_count, 1)
        self.assertEqual(self.used(), 1)
        self.report.assert_awaited_once()

    async def test_last_boundary_is_inside_the_five_second_budget(self):
        original = self.readback
        boundaries = 0

        def slow():
            nonlocal boundaries
            if self.live.fetch.await_count == 2:
                boundaries += 1
                self.now += 2.5
            return original()

        with patch.object(self, 'readback', slow):
            result = await self.bound()
        if result is Finding.EMPTY_OBSERVED:
            self.assertLess(self.now, 105.)
        self.assertEqual(boundaries, 1)
        self.assertIs(result, Finding.EMPTY_OBSERVED)

    async def test_exact_five_seconds_in_final_readback_must_stop(self):
        original = self.readback

        def late():
            if self.live.fetch.await_count == 2:
                self.now += 5
            return original()

        with patch.object(self, 'readback', late):
            self.assertIs(await self.bound(), Finding.UNKNOWN)
        self.assertEqual(self.live.fetch.await_count, 2)

    async def test_permit_expires_while_closing_final_store_read(self):
        class Clock:
            monotonic = staticmethod(time.monotonic)
            time = staticmethod(time.time)

        finished = 0

        @contextmanager
        def delayed(db):
            nonlocal finished
            with closing(db):
                yield db
            if self.live.fetch.await_count == 2:
                finished += 1
                Clock.time = staticmethod(lambda: self.permit.expires)

        with patch.object(auth, 'time', Clock), patch.object(auth, 'closing', delayed):
            self.assertIs(await self.bound(), Finding.UNKNOWN)
        self.assertEqual(finished, 1)
        self.assertEqual(self.live.fetch.await_count, 2)
        self.assertEqual(self.used(), 1)

    async def test_signed_observation_stops_on_voice_change_and_reused_context(self):
        async def changed(*args):
            result = await self.copy(*args)
            await self.live.event('VOICE_STATE_UPDATE', dict(guild_id=1, user_id=13, channel_id=102))
            return result
        self.backup.side_effect = changed
        self.assertIs(await self.bound(), Finding.UNKNOWN)
        self.assertEqual(self.used(), 1)
        self.assertIs(await self.bound(), Finding.UNKNOWN)
        self.backup.assert_awaited_once()
        self.report.assert_not_awaited()

    async def test_durable_receipt_must_survive_until_last_check(self):
        async def changed(*args):
            result = await self.copy(*args)
            with closing(sqlite3.connect(self.store)) as db:
                db.execute('UPDATE generation SET value=?', ('d'*32,))
                db.commit()
            return result
        self.backup.side_effect = changed
        self.assertIs(await self.bound(), Finding.UNKNOWN)
        self.assertEqual(self.used(), 1)
        self.report.assert_not_awaited()

    async def test_lock_returned_during_backup_stops_and_burns(self):
        async def release(*args):
            result = await self.copy(*args)
            self.evidence.lock.update(state='idle', holder=None)
            return result
        self.backup.side_effect = release
        self.assertIs(await self.bound(), Finding.UNKNOWN)
        self.assertEqual(self.used(), 1)
        self.report.assert_not_awaited()

    async def test_store_missing_locked_wrong_version_or_permissions_never_recreated(self):
        self.store.chmod(0o640)
        self.assertIs(await self.bound(), Finding.UNKNOWN)
        self.store.chmod(0o600)
        self.assertEqual(self.used(), 0)
        with closing(sqlite3.connect(self.store)) as db:
            db.execute('BEGIN IMMEDIATE')
            self.assertIs(await self.bound(), Finding.UNKNOWN)
            db.rollback()
            db.execute('UPDATE generation SET value=?', ('d'*32,))
            db.commit()
            self.assertIs(await self.bound(), Finding.UNKNOWN)
            db.execute('UPDATE generation SET value=?', ('e'*32,))
            db.execute('DROP TABLE observations')
            db.commit()
            self.assertIs(await self.bound(), Finding.UNKNOWN)
        self.store.unlink()
        self.assertIs(await self.bound(), Finding.UNKNOWN)
        self.assertFalse(self.store.exists())
        self.live.fetch.assert_not_awaited()

    async def test_reissued_permit_cannot_reuse_attempt_approval_or_lock(self):
        self.assertIs(await self.bound(), Finding.EMPTY_OBSERVED)
        e = self.evidence
        other = 'bbbbbbbb-1234-4000-a000-aaaaaaaaaaaa'
        for attempt, claim, approval in [('2', other, '1'*32), ('3', other, 'f'*32),
                                         ('3', e.lock['holder']['claim'], '1'*32)]:
            with patch.dict(e.runner, GITHUB_RUN_ATTEMPT=attempt), patch.dict(e.lock['holder'], claim=claim):
                permit = self.sign(replace(self.permit, approval=approval))
                with self.assertRaises(sqlite3.IntegrityError):
                    auth.Admission(permit, lambda: e).begin()
        self.assertEqual(self.used(), 1)

    async def race(self, *modes):
        root = self.store.parent
        (root/'input.json').write_text(json.dumps([self.install.public_key, self.evidence.plan,
                                                   self.permit.issued, self.permit.signature.hex()]))
        workers = []
        try:
            for mode in modes:
                workers.append(await asyncio.create_subprocess_exec(
                    sys.executable, '-B', '-c', _CHILD, str(root), mode, cwd=Path(__file__).resolve().parents[1],
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE))
            for worker in workers:
                self.assertEqual(await asyncio.wait_for(worker.stdout.readline(), 10), b'ready\n')
            for worker in workers:
                worker.stdin.write(b'start\n')
                worker.stdin.close()
            return sorted(await asyncio.wait_for(asyncio.gather(*(w.wait() for w in workers)), 10))
        finally:
            for worker in workers:
                if worker.returncode is None:
                    worker.kill()
                    await worker.wait()

    async def test_independent_processes_only_one_winner(self):
        self.assertEqual(await self.race('normal', 'normal'), [0, 9])
        self.assertEqual(self.used(), 1)

    async def test_crash_after_commit_does_not_restore_permit(self):
        self.assertEqual(await self.race('crash'), [31])
        self.assertEqual(await self.race('normal'), [9])
        self.assertEqual(self.used(), 1)
