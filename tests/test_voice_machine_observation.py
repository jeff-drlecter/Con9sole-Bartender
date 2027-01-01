"""Isolated machine identity exercises. No GitHub token request or deploy command."""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
from unittest.mock import Mock, patch

from scripts import voice_observation_enrollment as enroll
from scripts import voice_machine_observation as machine
from scripts import voice_workload as workload
from scripts.voice_observation import Finding
from test_voice_observation import ObservationFixture
from test_voice_observation_authority import inputs
from test_voice_observation_link import public, setup, identity
from test_gateway_reader import fixture
from test_voice_confirmation import frame


# Private test key stays inside an isolated process. Sign synthetic claims only.
_LAB = """
const c = require('node:crypto'), fs = require('node:fs');
const rows = JSON.parse(fs.readFileSync(0, 'ascii'));
const {privateKey, publicKey} = c.generateKeyPairSync('rsa', {modulusLength:2048});
const kid = 'local-fixture';
const jwk = {...publicKey.export({format:'jwk'}),use:'sig',alg:'RS256',kid};
const enc = x => Buffer.from(JSON.stringify(x)).toString('base64url');
const tokens = rows.map(([head, body])=>{
 const s = enc({kid,alg:'RS256',typ:'JWT',...head})+'.'+enc(body);
 return s+'.'+c.sign('RSA-SHA256',Buffer.from(s),privateKey).toString('base64url');
});
process.stdout.write(JSON.stringify([jwk,tokens]));
"""


class MachineTests(ObservationFixture):
    def test_reusable_job_adapter_binds_raw_challenge_and_never_returns_an_assertion(self):
        probe = """
const attest = require('./scripts/voice_workload_request.cjs');
const assert = require('node:assert/strict');
let issued = 0, submitted = 0;
const core = {async getIDToken(aud) {
  issued++;
  assert.equal(aud, process.argv[1]);
  return 'synthetic-test';
}};
const channel = {
  async currentChallenge() { return Buffer.from('test packet'); },
  async submitIdentity(digest, data) {
    submitted++;
    assert.ok(process.argv[1].endsWith(digest));
    assert.equal(data.toString(), 'synthetic-test');
  }
};
(async () => {
  assert.equal(await attest(core, channel), undefined);
  channel.submitIdentity = async () => { submitted++; throw Error('private detail'); };
  await assert.rejects(attest(core, channel), {message:'Workload observation unavailable'});
  channel.currentChallenge = async () => Buffer.alloc(0);
  await assert.rejects(attest(core, channel));
  assert.equal(issued, 2);
  assert.equal(submitted, 2);
})().catch(() => {process.exitCode = 1;});
"""
        out = subprocess.check_output([workload._NODE, '-e', probe, workload.audience(b'test packet')],
                                      cwd=Path(__file__).resolve().parents[1], timeout=5,
                                      env={'LC_ALL':'C'})
        self.assertEqual(out, b'')

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.root2 = Path(self.enterContext(tempfile.TemporaryDirectory(dir='/tmp'))).resolve()
        self.ctrl = self.root2/'issuer'
        self.bot = self.root2/'receiver'
        self.enterContext(patch.object(identity, '_CONTROLLER', self.ctrl))
        self.enterContext(patch.object(identity, '_BOT', self.bot))
        self.enterContext(patch.object(workload, '_NODE', Path(shutil.which('node'))))
        self.keys = []
        self.enterContext(patch.object(workload, '_keys', side_effect=lambda: self.keys))
        setup.initialize()
        self.bot.mkdir(0o700)
        self.subject = 'repo:jeff-drlecter/Con9sole-Bartender:ref:refs/heads/main'
        public(self.ctrl/'workload-policy.json',
               json.dumps(dict(receiver='a'*40, verifier='d'*40, subject=self.subject)).encode())
        release = replace(inputs(self.inspect()['plan_snapshot']), admin_session='')
        for name in ('approval_current', 'admin_premerge', 'admin_prerelease'):
            del release.gates[name]
        release.gates.update(scope_authorized=True, premerge_verified=True, prerelease_verified=True,
                             run_current=True, policy_current=True, independent_coverage=True)
        self.actual = machine.Receiver('a'*40, 'abc', 'a'*40, machine._PROTOCOL, True)
        self.state = machine.Evidence(release, self.actual, '1'*64, '2'*64)
        self.lock = release.lock
        self.enterContext(patch.object(machine.readback, 'lock_status', side_effect=lambda: self.lock))
        self.requests = 0
        self.coverage = Mock(side_effect=lambda scope, challenge:
                             machine.Coverage(challenge, scope, '3'*64, True, 0))

    def configure(self):
        client = enroll.provision_tls(False)
        bot = enroll.provision_tls(True)
        enroll.enroll_peer(False, (self.bot/'local.crt').read_bytes(), bot)
        enroll.enroll_peer(True, (self.ctrl/'local.crt').read_bytes(), client)
        self.enterContext(enroll.signing_session())

    def claims(self, audience):
        now = int(time.time())
        repo = 'jeff-drlecter/Con9sole-Bartender'
        return dict(iss='https://token.actions.githubusercontent.com', aud=audience, sub=self.subject,
                    exp=now+300, iat=now, nbf=now-5, jti='test-only-fixture-123',
                    repository=repo, repository_owner='jeff-drlecter', repository_id='1057886080',
                    repository_owner_id='232558228', repository_visibility='public', event_name='push',
                    ref='refs/heads/main', ref_type='branch', ref_protected='true',
                    runner_environment='github-hosted', sha='b'*40, run_id='123', run_attempt='2',
                    workflow_ref=repo+'/.github/workflows/fly-deploy.yml@refs/heads/main',
                    workflow_sha='b'*40, job_workflow_ref=repo+'/.github/workflows/voice-attest.yml@'+'d'*40,
                    job_workflow_sha='d'*40)

    def sign(self, rows):
        data = subprocess.check_output([workload._NODE, '-e', _LAB], env={'LC_ALL': 'C'},
                                       input=json.dumps(rows).encode(), timeout=6)
        key, tokens = json.loads(data)
        self.keys[:] = [key]
        return [value.encode() for value in tokens]

    def issue(self, scope):
        self.requests += 1
        return self.sign([({}, self.claims(workload.audience(scope)))])[0]

    async def exchange(self, inspect=None):
        a, b = socket.socketpair()
        async def connect():
            return a
        (status, result), observed = await asyncio.wait_for(asyncio.gather(
            machine.observe(lambda: self.actual, connect, lambda: self.state, self.issue, self.coverage),
            machine.receive(b, self.live.monitor, lambda: self.actual, inspect or self.inspect,
                            self.backup)), 15)
        self.assertIs(status, machine.Readiness.COMPATIBLE)
        return [result, observed]

    async def test_old_image_cannot_use_target_to_start_an_attempt(self):
        forbidden = Mock(side_effect=AssertionError)
        for installed, status in [(replace(self.actual, protocol='v2'), machine.Readiness.LEGACY),
                                  (None, machine.Readiness.HOLD)]:
            outcome = await machine.observe(lambda: installed, forbidden, forbidden, forbidden, forbidden)
            self.assertEqual(outcome, (status, Finding.UNKNOWN))
        forbidden.assert_not_called()

    def test_first_install_unknown_or_legacy_stays_closed_before_lock(self):
        with patch.object(machine.readback, '_held', side_effect=AssertionError) as gate:
            for receiver in (None, replace(self.actual, healthy=False),
                             replace(self.actual, running='e'*40), replace(self.actual, protocol='other')):
                self.assertIs(machine.preflight(receiver), machine.Readiness.HOLD)
            self.assertIs(machine.preflight(replace(self.actual, protocol='v2')), machine.Readiness.LEGACY)
            self.assertIs(machine.preflight(self.actual), machine.Readiness.COMPATIBLE)
            with self.assertRaises(TypeError):
                bool(machine.preflight(self.actual))
            gate.assert_not_called()
        self.assertEqual(self.requests, 0)
        self.backup.assert_not_awaited()

    async def test_unattended_observation_is_not_a_manual_confirmation_or_reusable(self):
        self.configure()
        self.assertEqual(await self.exchange(), [Finding.EMPTY_OBSERVED]*2)
        self.assertEqual(self.live.fetch.await_count, 2)
        self.assertEqual(self.live.query.await_count, 2)
        self.report.assert_not_awaited()
        self.assertIsNone(self.probe.confirmed)
        self.assertIsNone(self.probe.pair)
        self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.backup.assert_awaited_once()
        self.assertEqual(await self.probe.sample(frame('preflight', 'd')), 0)
        self.assertIsNone(await self.probe.sample(frame('after-backup', 'e')))

    async def test_bot_revision_changes_during_offloaded_inventory(self):
        self.configure()
        loop = asyncio.get_running_loop()
        def slow():
            event = self.live.event('VOICE_STATE_UPDATE', dict(guild_id=1, user_id=13, channel_id=102))
            asyncio.run_coroutine_threadsafe(event, loop).result(1)
            return self.inspect()
        self.assertEqual(await self.exchange(slow), [Finding.UNKNOWN]*2)
        self.live.fetch.assert_not_awaited()
        self.backup.assert_not_awaited()

    async def test_busy_stage(self):
        self.configure()
        self.live.guild._update_voice_state(dict(user_id=13, channel_id=102, suppress=True), 102)
        await self.live.event('VOICE_STATE_UPDATE', dict(guild_id=1, user_id=13, channel_id=102))
        self.assertEqual(await self.exchange(), [Finding.BUSY]*2)
        self.backup.assert_not_awaited()

    async def revoked_at(self, target):
        self.configure()
        calls = 0
        def inventory():
            nonlocal calls
            state = self.inspect()
            calls += 1
            if calls == target:
                (self.bot/'peer.crt').rename(self.bot/'withdrawn.crt')
            return state
        self.assertEqual(await self.exchange(inventory), [Finding.UNKNOWN]*2)
        self.assertEqual(calls, target)
        self.assertTrue((self.bot/'withdrawn.crt').is_file())

    async def test_peer_revoked_during_last_read_before_backup(self):
        await self.revoked_at(3)
        self.backup.assert_not_awaited()

    async def test_peer_revoked_during_last_read_before_reply(self):
        await self.revoked_at(6)
        self.backup.assert_awaited_once()
        self.assertEqual(self.live.fetch.await_count, 2)

    async def test_inconsistent_stage_cache_stops_as_unknown(self):
        self.configure()
        self.live.guild._voice_states.update(fixture((13, 102))._voice_states)
        self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.backup.assert_not_awaited()

    async def test_no_live_authorization_no_identity_request(self):
        self.configure()
        for name in self.state.release.gates:
            self.state.release.gates[name] = False
            self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
            self.state.release.gates[name] = True
        self.lock = dict(self.lock, state='idle', holder=None)
        self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.assertEqual(self.requests, 0)
        self.live.fetch.assert_not_awaited()

    async def test_authority_revoked_after_backup(self):
        self.configure()
        async def revoke(*args):
            receipt = await self.copy(*args)
            self.state.release.gates['scope_authorized'] = False
            return receipt
        self.backup.side_effect = revoke
        self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.assertEqual(self.live.fetch.await_count, 1)

    async def test_prior_receipt_is_not_a_post_backup_check(self):
        self.configure()
        self.coverage.side_effect = lambda scope, c: machine.Coverage(c, scope, self.state.premerge, True, 0)
        self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.assertEqual(self.live.fetch.await_count, 1)

    async def test_independent_coverage_lost_after_last_bot_sample(self):
        self.configure()
        def coverage(scope, c):
            return machine.Coverage(c, scope, '3'*64, self.coverage.call_count == 1, 0)
        self.coverage.side_effect = coverage
        self.assertEqual(await self.exchange(), [Finding.UNKNOWN, Finding.EMPTY_OBSERVED])
        self.assertEqual(self.live.fetch.await_count, 2)

    async def test_restore_must_match_the_original_snapshot(self):
        self.configure()
        async def changed(*args):
            return replace(await self.copy(*args), snapshot='f'*64)
        self.backup.side_effect = changed
        self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.coverage.assert_not_called()

    def test_signed_workload_bound_to_scope_and_immutable_workflow(self):
        scope = b'isolated-machine-scope'
        fields = dict(attempt='123.2', target='b'*40, verifier='d'*40, subject=self.subject)
        claims = self.claims(workload.audience(scope))
        bad = [dict(aud='other'), dict(iss='other'), dict(sub='other'), dict(environment='production'),
               dict(repository_id='1'), dict(repository_owner_id='1'), dict(ref_protected='false'),
               dict(event_name='pull_request'), dict(runner_environment='self-hosted'),
               dict(workflow_sha='e'*40), dict(job_workflow_sha='e'*40), dict(job_workflow_ref='other'),
               dict(run_id='124'), dict(run_attempt='3'), dict(sha='e'*40), dict(iat=True),
               dict(nbf=claims['iat']+300), dict(exp=claims['iat']-1), dict(iat=claims['iat']-300)]
        rows = [({}, claims)] + [({}, dict(claims, **change)) for change in bad]
        rows.extend((header, claims) for header in ({'alg':'none'}, {'kid':'other'}, {'crit':['x']}))
        good, *invalid = self.sign(rows)
        workload.authenticate(good, scope, fields)
        invalid.append(good[:-4] + b'AAAA')
        for index, compact in enumerate(invalid):
            with self.subTest(index=index), self.assertRaises((ValueError, subprocess.CalledProcessError)):
                workload.authenticate(compact, scope, fields)
        with self.assertRaises(ValueError):
            workload.authenticate(good, scope+b'changed', fields)
        self.keys *= 2
        with self.assertRaises(ValueError):
            workload.authenticate(good, scope, fields)
