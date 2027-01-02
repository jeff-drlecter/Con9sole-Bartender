"""Isolated machine identity exercises. No GitHub token request or deploy command."""
import asyncio
from dataclasses import replace
import json
import hashlib
import sqlite3
from contextlib import closing
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import textwrap
import time
from unittest.mock import AsyncMock, Mock, patch
import os

from scripts import voice_observation_enrollment as enroll
from scripts import voice_machine_observation as machine
from scripts import voice_workload as workload
from scripts import voice_direct as direct
from scripts import automatic_release as auto, release_dispatch as dispatch
from scripts import voice_release_authority as authority
from test_voice_fence import setup as setup_fence, proposal
from scripts import voice_workload_link as link
from scripts import voice_private_transport as transport
from scripts.voice_observation import Finding
from test_voice_observation import ObservationFixture
from test_voice_observation_authority import inputs
from test_voice_observation_link import public, setup, identity, tool
from test_gateway_reader import fixture
from test_voice_confirmation import frame


# Private test key stays inside an isolated process. Sign synthetic claims only.
_LAB = """
const c = require('node:crypto');
const {privateKey, publicKey} = c.generateKeyPairSync('rsa', {modulusLength:2048});
const kid = 'local-fixture';
const jwk = {...publicKey.export({format:'jwk'}),use:'sig',alg:'RS256',kid};
const enc = x => Buffer.from(JSON.stringify(x)).toString('base64url');
require('node:readline').createInterface({input:process.stdin}).on('line', line => {
 const tokens = JSON.parse(line).map(([head, body])=>{
  const s = enc({kid,alg:'RS256',typ:'JWT',...head})+'.'+enc(body);
  return s+'.'+c.sign('RSA-SHA256',Buffer.from(s),privateKey).toString('base64url');
 });
 process.stdout.write(JSON.stringify([jwk,tokens])+'\\n');
});
"""


class MachineTests(ObservationFixture):
    def workflow(self):
        return (Path(__file__).resolve().parents[1]/'.github/workflows/voice-attest.yml').read_text()

    def test_reusable_workflow_limits(self):
        source = self.workflow()
        self.assertEqual(source.split('on: ', 1)[1].splitlines()[0], 'workflow_call')
        self.assertEqual(source.count('id-token: write'), 1)
        self.assertIn('permissions: {}', source)
        for word in ('github.event.inputs', 'workflow_dispatch', 'secrets.', 'contents:', 'actions/checkout',
                     'environment:', 'continue-on-error', 'GITHUB_OUTPUT', 'pull_request:'):
            self.assertNotIn(word, source)
        self.assertEqual(source.count('uses: '), 1)
        self.assertIn('actions/github-script@ed597411d8f924073f98dfc5c65a23a2325f34cd', source)
        check = textwrap.dedent(source.split('run: |\n', 1)[1].split('\n      - name:', 1)[0])
        env = {**self.state.release.runner, 'BRANCH_PROTECTED':'true', 'OWNER_ID':'232558228',
               'REPOSITORY_ID':'1057886080','RUNNER_ENVIRONMENT':'github-hosted',
               'CALLER':machine.auth._WORKFLOW, 'CALLER_SHA':'b'*40}
        for name in ('', 'GITHUB_REPOSITORY','BRANCH_PROTECTED','OWNER_ID','REPOSITORY_ID','GITHUB_REF',
                     'GITHUB_EVENT_NAME','CALLER','CALLER_SHA','RUNNER_ENVIRONMENT','RUNNER_DEBUG'):
            actual = {**env, name:'invalid'} if name else env
            rc = subprocess.run(['/bin/bash', '-c', check], env=actual, timeout=2).returncode
            self.assertEqual(rc == 0, not name, name)
        for addr in ('example.com', '127.0.0.1', '1.2.3.4', '169.254.1.1'):
            with self.assertRaises(ValueError):
                link.registration(addr)

    async def test_legacy_before_workload_handshake(self):
        old = replace(self.actual, protocol='v2')
        forbidden = Mock(side_effect=AssertionError)
        a, b = socket.socketpair()
        with b, patch.object(link, '_accept', forbidden):
            result = await link.observe_job(a, lambda: old, forbidden, forbidden, forbidden)
            self.assertEqual(result, (machine.Readiness.LEGACY, Finding.UNKNOWN))
            self.assertEqual(b.recv(1), b'')
        forbidden.assert_not_called()

    def run_record(self):
        repo = dict(id=1057886080, full_name=machine.auth.REPO, private=False, owner={'id':232558228})
        return dict(id=123,run_attempt=2,workflow_id=195784690,path='.github/workflows/fly-deploy.yml',
                    event='push', head_branch='main', head_sha='b'*40, status='in_progress', conclusion=None,
                    repository=repo, head_repository=repo,
                    referenced_workflows=[dict(path=self.claims('unused')['job_workflow_ref'],sha='d'*40)])

    def test_public_run_must_still_be_live_and_pinned(self):
        fields = dict(attempt='123.2', target='b'*40, verifier='d'*40)
        row = self.run_record()
        with patch.object(workload, '_public_json', return_value=row) as fetch:
            workload.current_run(fields)
            fetch.assert_called_once_with('https://api.github.com/repos/jeff-drlecter/Con9sole-Bartender/actions/runs/123')
            for change in (dict(run_attempt=3), dict(run_attempt=True),dict(id=122),dict(workflow_id=1),
                           dict(status='completed'),dict(conclusion='failure'),dict(head_sha='a'*40),
                           dict(event='pull_request'),dict(head_branch='other'),dict(referenced_workflows=[]),
                           dict(head_repository=dict(row['repository'], id=1)),
                           dict(referenced_workflows=[dict(row['referenced_workflows'][0],sha='c'*40)])):
                fetch.return_value = dict(row, **change)
                with self.assertRaises(ValueError):
                    workload.current_run(fields)

    def test_private_route_is_local_policy_only(self):
        base = dict(source='fdaa:1::1', receiver='fdaa:1::2', port=8443, machine='abc')
        for server, folder in ((True, self.bot), (False, self.ctrl)):
            data = base if server else dict(base, ingress='10.0.0.1', runner='10.0.0.2')
            path = folder/'private-route.json'
            public(path, json.dumps(data).encode())
            self.assertEqual(transport._load(server), transport.Route(**data))
            for change in (dict(source='::1'), dict(receiver='fdaa:1::1'), dict(receiver='fdaa:1::2%eth0'),
                           dict(receiver='::ffff:10.0.0.1'), dict(port=0), dict(port=True),
                           dict(ingress='0.0.0.0'), dict(runner='127.0.0.1'), dict(runner='10.0.0.1'),
                           dict(machine=''), dict(extra='public')):
                public(path, json.dumps(dict(data, **change)).encode())
                with self.assertRaises(ValueError):
                    transport._load(server)

    def listener(self, ipv6=False):
        sock = self.enterContext(socket.socket(socket.AF_INET6 if ipv6 else socket.AF_INET))
        sock.bind(('::1' if ipv6 else '127.0.0.1', 0))
        sock.setblocking(False)
        sock.listen(1)
        return sock

    async def test_legacy_closes_inherited_listener_before_accept(self):
        old = replace(self.actual, protocol='v2')
        forbidden = Mock(side_effect=AssertionError)
        listener = self.listener()
        with patch.object(transport, '_load', forbidden):
            result = await transport.controller(listener, lambda:old, forbidden, forbidden)
        self.assertEqual(result, (machine.Readiness.LEGACY, Finding.UNKNOWN))
        self.assertEqual(listener.fileno(), -1)
        forbidden.assert_not_called()

    async def test_private_route_rejects_unexpected_source_and_port(self):
        listener = self.listener()
        ip, port = listener.getsockname()
        with self.assertRaises(ValueError):
            await transport._accept(listener, socket.AF_INET, ip, 0, ip)
        with socket.create_connection((ip, port), timeout=1):
            with self.assertRaises(ValueError):
                await transport._accept(listener, socket.AF_INET, ip, port, '10.0.0.2')
        self.assertEqual(listener.fileno(), -1)

    async def test_private_tcp_handoff(self):
        self.assertEqual(await self.job('tcp'),
                         ((machine.Readiness.COMPATIBLE, Finding.EMPTY_OBSERVED), [1,0,1]))
        self.assertEqual(self.live.fetch.await_count, 2)
        self.backup.assert_awaited_once()
        self.report.assert_not_awaited()
        self.assertIsNone(self.probe.confirmed)

    async def test_private_tcp_issuer_revocation_at_backup(self):
        self.assertEqual(await self.job('tcp_issuer'),
                         ((machine.Readiness.COMPATIBLE, Finding.UNKNOWN), [1,1,1]))
        self.assertEqual(self.live.fetch.await_count, 1)

    async def test_private_tcp_receiver_revocation_at_backup(self):
        self.assertEqual(await self.job('tcp_receiver'),
                         ((machine.Readiness.COMPATIBLE, Finding.UNKNOWN), [1,1,1]))
        self.assertEqual(self.live.fetch.await_count, 1)

    async def test_private_tcp_disconnect_after_identity(self):
        self.assertEqual(await self.job('tcp_drop'),
                         ((machine.Readiness.COMPATIBLE, Finding.UNKNOWN), [1,1,1]))
        self.backup.assert_awaited_once()
        self.assertIsNone(self.probe.confirmed)

    async def job(self, mode):
        # Run the reusable job's actual script. Substitute only the toolkit,
        # fixture enrollment and a connected socket pair. No listener or DNS.
        self.configure(workload_leaf=True)
        if mode.startswith('direct_shadow_auto'):
            self.state.release.runner['GITHUB_RUN_ATTEMPT'] = '1'
            self.state.release.gates.update(approval_current=True, range_authorized=True,
                                            single_machine=True, production_protected=True)
        first = self.run_record()
        last = dict(first, status='completed') if mode == 'ended' else first
        self.run_read = self.enterContext(patch.object(workload, '_public_json', side_effect=[first,last]))
        profile, digest = link.direct_registration('abc')
        source = self.workflow()
        if mode != 'unenrolled':
            source = link.enrolled_workflow(source, digest)
        if mode == 'different_profile':
            profile += ' '
        if mode == 'different_peer':
            (self.ctrl/'workload.crt').rename(self.ctrl/'old.crt')
            (self.ctrl/'workload.key').rename(self.ctrl/'old.key')
            enroll.provision_tls(False, workload=True)
        if mode == 'revoked':
            async def revoke(*args):
                receipt = await self.copy(*args)
                (self.ctrl/'workload.crt').rename(self.ctrl/'withdrawn.crt')
                return receipt
            self.backup.side_effect = revoke
        js = textwrap.dedent(source.split('script: |\n',1)[1])
        harness = """
const net = require('node:net'), library = require('node:tls');
const {profile, body, script, fd, mode, signer} = JSON.parse(require('node:fs').readFileSync(0,'utf8'));
process.env.OBSERVER_PUBLIC_PROFILE = profile;
if (mode !== 'no_exec') process.env.C9_OBSERVE_EXEC = 'fixture';
let calls=0, failed=0, bridges=0;
const toolkit = {
  isDebug: () => false,
  setFailed: () => failed++,
  async getIDToken(aud) {
    calls++;
    if (signer == null || calls !== 1) throw Error();
    // Sign each fresh challenge with the suite's disposable issuer.
    // No private key leaves the issuer process.
    const peer = new net.Socket({fd:signer,readable:true,writable:true});
    const lines = require('node:readline').createInterface({input:peer});
    try {
      const reply = require('node:events').once(lines, 'line');
      peer.write(JSON.stringify([[{}, {...body,aud}]])+'\\n');
      const [, [token]] = JSON.parse((await reply)[0]);
      return token;
    } finally {
      lines.close();
      peer.destroy();
    }
  }
};
let round = 0, port;
globalThis.fetch = async (url, opts) => {
  const {command, stdin, timeout} = JSON.parse(opts.body);
  const n = round++;
  if (url !== 'https://api.machines.dev/v1/apps/con9sole-bartender/machines/abc/exec' ||
      opts.method !== 'POST' || opts.redirect !== 'error' || opts.headers.Authorization !== 'Bearer fixture' ||
      command.join(' ') !== '/usr/local/bin/python -I /app/scripts/voice_direct_exec.py' ||
      timeout !== (n===2 ? 300 : 5) || !stdin.startsWith(n+':') || n>3 ||
      Buffer.from(stdin.slice(2),'base64').includes('eyJraWQiOi')) throw Error();
  if (mode === 'direct_drop' && n === 3) throw Error();
  port ??= new net.Socket({fd,readable:true,writable:true});
  const data = await new Promise((resolve,reject) => {
    port.once('data',resolve);
    port.once('end',reject);
    port.write(stdin+'\\n');
  });
  // A nonzero command can still return HTTP 200 with valid TLS bytes.
  const exit_code = mode === 'direct_fail' ? 1 : 0;
  return new Response(JSON.stringify({exit_code,exit_signal:0,stderr:'',stdout:data.toString()}));
};
function modules(name) {
  if (name !== 'node:tls') return require(name);
  return {connect(opts) {
    bridges++;
    if (mode.startsWith('direct')) return library.connect(opts);
    if (mode.startsWith('tcp')) {
      const client = library.connect({...opts, socket:undefined, host:'127.0.0.1', port:fd});
      if (mode === 'tcp_drop') {
        const send = client.write.bind(client);
        client.write = chunk => send(chunk, () => client.end());
      }
      return client;
    }
    const stream = library.connect({...opts, socket:new net.Socket({fd,readable:true,writable:true})});
    if (mode === 'timeout') setImmediate(()=>stream.emit('timeout'));
    if (mode === 'closed') setImmediate(()=>stream.destroy());
    return stream;
  }};
}
const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
new AsyncFunction('require','core',script)(modules,toolkit)
 .then(()=>{port?.destroy(); process.stdout.write(JSON.stringify([calls,failed,bridges,...(mode.startsWith('direct')?[round]:[])]));})
 .catch(()=>{process.exitCode=1;});
"""
        tcp = mode.startswith('tcp')
        if tcp:
            src, dst = self.listener(), self.listener(ipv6=True)
            # Only substitute loopback addresses and ephemeral ports. Both
            # TCP connections, TLS handshakes and trust files remain real.
            route = transport.Route('abc', '::1', '::1', dst.getsockname()[1], '127.0.0.1', '127.0.0.1')
            self.enterContext(patch.object(transport, '_JOB_PORT', src.getsockname()[1]))
            routes = {False:route, True:replace(route, ingress='', runner='')}
            self.enterContext(patch.object(transport, '_load', side_effect=routes.__getitem__))
            if mode in ('tcp_issuer','tcp_receiver'):
                async def withdraw(*args):
                    receipt = await self.copy(*args)
                    del routes[mode == 'tcp_receiver']
                    return receipt
                self.backup.side_effect = withdraw
        else:
            src, dst = socket.socketpair()
        claims = self.claims('unbound')
        if mode.startswith('direct_shadow_auto'):
            claims['run_attempt'] = '1'
        if mode == 'wrong_attempt':
            claims['run_attempt'] = '9'
        with src, dst:
            fd = src.getsockname()[1] if tcp else dst.fileno()
            signer = None
            if tcp or mode.startswith('direct') or mode in ('match','ended','revoked','wrong_attempt'):
                self.sign([])  # Obtain the public fixture key before starting the exchange.
                signer = self.issuer(self.node).fileno()
            handles = (() if tcp else (fd,)) + (() if signer is None else (signer,))
            proc = await asyncio.create_subprocess_exec(
                str(self.node), '-e', harness, pass_fds=handles, env={'LC_ALL':'C'},
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            if not tcp:
                dst.close()
            try:
                proc.stdin.write(json.dumps(dict(profile=profile, body=claims, script=js, fd=fd, mode=mode, signer=signer)).encode())
                await proc.stdin.drain()
                proc.stdin.close()
                if mode in ('timeout','closed'):
                    # Keep our side open without a handshake. A clean exit
                    # without a settled script would produce no result here.
                    self.assertEqual(await asyncio.wait_for(proc.wait(), 7), 0)
                    return json.loads(await proc.stdout.read())
                async def connect():
                    a,b = socket.socketpair()
                    self.receiver = asyncio.create_task(machine.receive(
                        b, self.live.monitor, lambda: self.actual, self.inspect, self.backup))
                    return a
                self.receiver = None
                if mode.startswith('direct'):
                    result = await self.direct_job(src, connect, mode)
                elif tcp:
                    result, _ = await asyncio.wait_for(asyncio.gather(
                        transport.controller(src, lambda:self.actual, lambda:self.state, self.coverage),
                        transport.receiver(dst, self.live.monitor, lambda:self.actual, self.inspect, self.backup)
                    ), 12)
                    self.assertEqual((src.fileno(), dst.fileno()), (-1,-1))
                else:
                    result = await asyncio.wait_for(link.observe_job(src, lambda:self.actual, connect,
                                                    lambda:self.state, self.coverage),12)
                if self.receiver is not None:
                    await asyncio.wait_for(self.receiver,5)
                self.assertEqual(await asyncio.wait_for(proc.wait(),5), 0)
                return result, json.loads(await proc.stdout.read())
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()

    def provision_approval(self, fence):
        key = self.root2/'isolated-policy-service'
        tool('/usr/bin/ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', key)
        public(self.ctrl.parent/'machine-approver.pub', b' '.join(key.with_suffix('.pub').read_bytes().split()[:2]))
        path = self.ctrl/'machine-approval.json'
        public(path, authority._payload(self.state, fence.grant, ('b'*40,), 1))
        tool('/usr/bin/ssh-keygen', '-Y', 'sign', '-f', key, '-n', authority._PURPOSE, path)
        key.unlink()
        public(self.ctrl/'machine-approval.sig', path.with_suffix('.json.sig').read_bytes())
        repo = self.run_record()['repository']
        self.api = {
            '/branches/main': dict(name='main', protected=True,
                                   commit=dict(sha='b'*40, parents=[dict(sha='a'*40)])),
            '/pulls/1': dict(number=1, state='closed', merged=True, merge_commit_sha='b'*40,
                             head=dict(repo=repo, sha='c'*40), base=dict(repo=repo, ref='main', sha='a'*40)),
            '/actions/runs/555': dict(id=555, workflow_id=310528668, path='.github/workflows/python-checks.yml',
                                      status='completed', conclusion='success', event='pull_request', run_attempt=1,
                                      head_sha='c'*40, repository=repo, head_repository=repo, pull_requests=[]),
            '/actions/runs/123': self.run_record(),
        }
        self.enterContext(patch.object(workload, '_public_json',
                                       side_effect=lambda url: self.api[url.removeprefix(authority._API)]))

    async def test_direct_missing_mandate_does_not_claim(self):
        self.configure()
        self.state = replace(self.state, release=proposal(self.state.release))
        forbidden = Mock(side_effect=AssertionError)
        status, finding = await direct.observe(lambda:self.actual, forbidden, forbidden, forbidden,
                                                lambda:self.state, forbidden)
        self.assertEqual((status, finding), (machine.Readiness.HOLD, Finding.UNKNOWN))
        forbidden.assert_not_called()

    def test_approval_requires_signed_exact_history_and_live_ci(self):
        self.configure()
        self.state = replace(self.state, release=proposal(self.state.release))
        fence = setup_fence(self.root2, self.state.release)
        self.provision_approval(fence)
        mandate = authority.read(self.state)
        self.assertEqual(mandate.grant, fence.grant)
        pr = self.api['/pulls/1']
        ci = self.api['/actions/runs/555']
        with patch.dict(ci, pull_requests=[dict(number=1, head=pr['head'], base=pr['base'])]):
            mandate.live(self.state)
            for mismatch in (dict(ref='release'), dict(sha='d'*40), dict(repo=dict(id=7))):
                with patch.dict(ci['pull_requests'][0], base=pr['base'] | mismatch), self.assertRaises(ValueError):
                    mandate.live(self.state)
        with patch.dict(pr['base'], sha='d'*40), self.assertRaises(ValueError):
            mandate.live(self.state)
        # With two pending merges the tested base is the immediate parent, not the running image.
        with patch.dict(pr['base'], sha='e'*40), patch.dict(self.api['/branches/main']['commit'],
                parents=[dict(sha='e'*40)]), patch.dict(self.api, {
                    '/git/commits/'+'e'*40: dict(sha='e'*40, parents=[dict(sha='a'*40)])}):
            fields = authority.lock.intent(self.state.release)
            authority._read_github(fields, ('e'*40, 'b'*40), 1)
            with self.assertRaises(ValueError):
                authority._read_github(fields, ('b'*40,), 1)
        for route, key, value in (
                ('/branches/main', 'protected', False),
                ('/branches/main', 'commit', dict(sha='b'*40, parents=[dict(sha='d'*40)])),
                ('/pulls/1', 'merge_commit_sha', 'f'*40), ('/pulls/1', 'merged', False),
                ('/actions/runs/555', 'conclusion', 'cancelled'), ('/actions/runs/555', 'run_attempt', 2),
                ('/actions/runs/555', 'head_sha', 'd'*40), ('/actions/runs/555', 'workflow_id', 1),
                ('/actions/runs/555', 'pull_requests', [dict(number=2)])):
            with patch.dict(self.api[route], {key:value}), self.assertRaises(ValueError):
                mandate.live(self.state)
        with self.assertRaises(ValueError):
            mandate.check(replace(self.state, prerelease='7'*64))
        public(self.ctrl/'machine-approval.sig', b'withdrawn')
        with self.assertRaises(ValueError):
            mandate.check(self.state)
        with self.assertRaises(subprocess.CalledProcessError):
            authority.read(self.state)
        self.assertEqual(fence.authority.read().phase, 'closed')

    async def direct_job(self, src, connect, mode):
        path = str(self.root2/'attest.sock')
        self.enterContext(patch.object(direct.bridge, 'ENDPOINT', path))
        self.state = replace(self.state, release=proposal(self.state.release))
        fence = setup_fence(self.ctrl if mode.startswith('direct_shadow_auto') else self.root2,
                            self.state.release)
        self.provision_approval(fence)
        if mode.startswith('direct_shadow_auto'):
            self.api['/actions/runs/123']['run_attempt'] = 1
        self.assertEqual(fence.authority.read().phase, 'closed')
        self.assertNotIn('holder', self.state.release.lock)
        if mode in ('direct_revoke', 'direct_withdraw', 'direct_advanced'):
            observe = machine.observe

            async def revoke(*args):
                result = await observe(*args)
                self.assertIs(result[1], Finding.EMPTY_OBSERVED)
                if mode == 'direct_revoke':
                    old = fence.authority.read()
                    self.assertTrue(fence.authority.compare_and_swap(old, replace(old, sole_authority=False)))
                elif mode == 'direct_withdraw':
                    (self.ctrl/'machine-approval.json').unlink()
                else:
                    self.api['/branches/main']['commit']['sha'] = 'f'*40
                self.withdrawn = True
                return result
            self.enterContext(patch.object(machine, 'observe', revoke))
        ready = asyncio.Event()
        def acquire(grant):
            self.assertEqual(grant, fence.grant)
            return fence
        def listener():
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(path)
            Path(path).chmod(0o600)
            sock.setblocking(False)
            sock.listen(1)
            ready.set()
            return sock
        async def fly():
            await ready.wait()
            reader, writer = await asyncio.open_connection(sock=src)
            try:
                for _ in range(4):
                    data = await reader.readline()
                    if not data:
                        # Propagate actual client EOF to the synthetic host.
                        # Do not make both negative fixtures sleep through
                        # a full real timeout after the job already exited.
                        if mode in ('direct_drop', 'direct_fail'):
                            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as lost:
                                lost.connect(path)
                                lost.shutdown(socket.SHUT_WR)
                        break
                    try:
                        result = await asyncio.to_thread(direct.bridge.exchange, data.rstrip(b'\n'))
                    except ValueError:
                        if (mode not in ('direct_revoke', 'direct_withdraw', 'direct_advanced')
                                and not mode.startswith('direct_shadow_')):
                            raise
                        break
                    writer.write(result)
                    await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
        archive = None
        if mode.startswith('direct_shadow'):
            from scripts import backup_runtime
            self.enterContext(patch.object(backup_runtime, 'checked_usage',
                                           return_value=Mock(total=10**8, free=80_000_000)))
            await self.start_shadow()
            connect = direct.connect_shadow

            async def archive(target, tag):
                self.tags.append(tag)
                if mode == 'direct_shadow_stale':
                    tag = '0' * 64
                folder, _ = await asyncio.to_thread(backup_runtime.backup, self.root, target,
                                                    environ={}, observation=tag)
                if mode == 'direct_shadow_corrupt':
                    (folder/'stores'/'squad_plans.json').write_bytes(b'{}')
                if mode == 'direct_shadow_revoke':
                    (self.bot/'shadow-only').unlink()
                if mode == 'direct_shadow_restart':
                    self.live.monitor.invalidate()
                if mode == 'direct_shadow_manual':
                    self.probe.attempts.add('456.1')
                if mode == 'direct_shadow_version':
                    self.live.monitor.bot.resident_search = object()
                return folder.name

        with patch.object(machine.readback, 'lock_status', side_effect=AssertionError('Mac lock')):
            result, _ = await asyncio.wait_for(asyncio.gather(
                self.automatic(listener, fence, mode) if mode.startswith('direct_shadow_auto') else
                direct.observe(lambda:self.actual, acquire, listener, connect, lambda:self.state, self.coverage,
                               archive=archive),
                fly()), 12)
        with self.assertRaises(ValueError):
            fence.claim(self.state.release)
        return result

    async def automatic(self, listener, fence, mode):
        """Isolated host. The caller, receiver, normal backup and ledger are real.
        The public API, pinned source inventory, hardware witness and send are fixtures.
        """
        from scripts import backup_runtime
        from types import SimpleNamespace

        release = self.state.release
        controlled = '_pinned_' in mode
        signed = '_signedpeer_' in mode
        if controlled and not signed:
            from test_release_witness import separate_peer
            terminal = ('candidate' if mode.endswith('_healthy') else
                        'previous' if mode.endswith('_failed') else 'deny')
            fence.authority = self.enterContext(separate_peer(
                self.root2/'independent', fence.authority.read(), terminal=terminal))
        elif not controlled:
            fence.claim(release)
        env = dict(release.runner, GITHUB_REPOSITORY_ID=workload._ID,
                   GITHUB_REPOSITORY_OWNER_ID=workload._OWNER,
                   RESIDENT_ROUTE='image', RESIDENT_BEFORE='a'*40, RESIDENT_ENABLED='1', PERSISTENT_VOLUME='vol_fixture')
        key = self.root2/'release-issuer'
        def fresh(name):
            tool('/usr/bin/ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', name)
            return ' '.join(name.with_suffix('.pub').read_text().split()[:2])
        trust = auto.release_control.Trust('abc', fence.grant.generation, fresh(key), fresh(self.root2/'lock'))
        self.enterContext(patch.object(auto.release_control, '_enrollment', return_value=trust))
        payload = self.ctrl/'automatic-release.json'
        public(payload, auto._policy(self.state, fence.grant, authority._material()[1], 'image', 'a'*40, '1', 'vol_fixture'))
        tool('/usr/bin/ssh-keygen', '-Y', 'sign', '-f', key, '-n', auto._PURPOSE, payload)
        if controlled:
            from test_release_witness import peer_pins
            pins = peer_pins(self.root2/'independent', create_keys=signed)
            store = self.ctrl.parent/'store'
            store.mkdir(mode=0o700)
            legacy = store/'release.sqlite3'
            legacy.touch(mode=0o600)
            row = ('first', 'actor', 'ticket', 1, 'a'*40, 'time', 'closed', None,
                   'done', 'deployed', '1', 'a'*40, 'a'*40, 'a'*40)
            retired = 'retired:' + trust.generation
            with closing(sqlite3.connect(legacy)) as db:
                db.execute('CREATE TABLE identity(scope TEXT PRIMARY KEY)')
                db.execute('INSERT INTO identity VALUES (?)', (retired,))
                db.execute('CREATE TABLE claims (' + ','.join('c'+str(i) for i in range(14)) + ')')
                db.execute('INSERT INTO claims VALUES (' + ','.join('?'*14) + ')', row)
                db.commit()
            digest = hashlib.sha256(json.dumps([row], separators=(',', ':')).encode()).hexdigest()
            images = self.ctrl/'release-images.json'
            public(images, dispatch.image_document(trust, authority._material()[0], payload.read_bytes(),
                   previous='1'*64, target='2'*64, legacy=digest, recover=not mode.endswith('_denied'), **pins))
            tool('/usr/bin/ssh-keygen', '-Y', 'sign', '-f', key, '-n', dispatch._PURPOSE, images)
            public(self.ctrl/'release-images.sig', images.with_suffix('.json.sig').read_bytes())
        key.unlink()
        public(self.ctrl/'automatic-release.sig', payload.with_suffix('.json.sig').read_bytes())
        self.enterContext(patch.object(auto.release_admission, '_history'))
        self.enterContext(patch.object(auto.resident_release, 'plan', return_value=None))

        # Disposable, dedicated controller agent. The real adapter sees only
        # a public pin and a socket. The observation agent stays separate.
        agent = self.ctrl/'lock-attestor.sock'
        with self.assertRaises(FileNotFoundError):
            auto._agent(trust)
        proc = subprocess.Popen(['/usr/bin/ssh-agent', '-D', '-P', '', '-a', agent, '-t', '60'],
                                env={'LC_ALL':'C'}, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, umask=0o077)
        def stop():
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=3)
        self.addCleanup(stop)
        for _ in range(150):
            if agent.is_socket() or proc.poll() is not None:
                break
            await asyncio.sleep(.01)
        self.assertTrue(agent.is_socket())
        lock_key = self.root2/'lock'
        tool('/usr/bin/ssh-add','-q',lock_key,agent=agent)
        lock_key.unlink()
        with self.assertRaises(ValueError):
            auto._agent(replace(trust,controller=trust.issuer))
        proofs = []
        original_attest = auto._attest
        def attest(*args):
            if proofs and mode.endswith('_replay'):
                return proofs[0]
            proof = original_attest(*args)
            proofs.append(proof)
            return proof
        self.enterContext(patch.object(auto, '_attest', side_effect=attest))

        write = backup_runtime.backup
        def archive(*args, **options):
            folder, manifest = write(*args, **options)
            self.tags.append(options['observation'])
            self.staged = folder
            self.normal = folder.parent.parent / folder.name
            self.inode = (folder/'stores'/'squad_plans.json').stat().st_ino
            if mode.endswith('_withdraw'):
                payload.unlink()
            if mode.endswith('_backup'):
                (folder/'stores'/'squad_plans.json').write_bytes(b'{}')
            if mode.endswith('_collision'):
                self.normal.mkdir()
                (self.normal/'keep').write_bytes(b'prior')
            if mode.endswith('_unplug'):
                stop()
            return folder, manifest
        self.enterContext(patch.object(backup_runtime, 'backup', archive))

        def coverage(scope, challenge):
            sample = self.coverage(scope, challenge)
            if mode.endswith('_active') and fence.authority.read().phase == 'uncertain':
                return replace(sample, humans=1)
            return sample

        def send(request):
            if mode.endswith('_expired'):
                with patch.object(auto, 'time', Mock(time=lambda: request.expires,
                                                     monotonic=lambda: request.checked_mono)):
                    request.require_fresh()
            request.require_fresh()
            self.sent.append(request)
            if mode.endswith('_lost'):
                raise TimeoutError
            return True
        if mode.endswith('_plan'):
            original = auto.voice_fence.Fence.seal
            def changed(instance, release):
                original(instance, release)
                path = self.root/'squad_plans.json'
                path.write_bytes(path.read_bytes()+b' ')
            self.enterContext(patch.object(auto.voice_fence.Fence, 'seal', changed))
        self.sent = []
        self.machines = [dict(id='abc', state='started', config=dict(image=env['IMAGE'],
                               mounts=[dict(path='/data', volume='vol_fixture')]))]
        host = SimpleNamespace(operations=lambda:self.state, inventory=lambda:self.actual, listen=listener,
                               coverage=coverage, data=self.root, app=self.root, submit=send,
                               witness=fence.authority, machines=lambda:self.machines)
        self.fence = fence
        def stub(request, *args):
            return send(request)

        if controlled:
            old = dispatch._image('a'*40, '1'*64)
            new = dispatch._image('b'*40, '2'*64)
            host.running_image = lambda machine: self.sent[-1] if self.sent else old
            def swap(command, volume, before, ready):
                after = command[3]
                self.assertEqual(command, ('flyctl','deploy','--image',after,'--ha=false','--update-only',
                                           '--only-machines','abc','--strategy','rolling','--app','con9sole-bartender'))
                self.assertEqual((volume,before), ('vol_fixture',host.running_image('abc')))
                if mode.endswith('_late_voice'):
                    self.coverage.side_effect = lambda scope,c: machine.Coverage(c,scope,'3'*64,True,1)
                if mode.endswith('_late_revoke'):
                    (self.ctrl/'release-images.sig').unlink()
                if mode.endswith('_late_agent'):
                    stop()
                if mode.endswith('_late_archive'):
                    (self.normal/'stores'/'squad_plans.json').write_bytes(b'{}')
                ready()
                self.sent.append(after)
                self.machines[0]['config']['image'] = after
                if mode.endswith('_lost'):
                    raise TimeoutError
                if mode.endswith('_different_peer'):
                    # Wrong certificate only after the acknowledged launch.
                    root = self.root2/'independent'
                    (root/'client'/'peer.crt').write_bytes((root/'client'/'local.crt').read_bytes())
                return True
            def health(machine, image, binding):
                self.assertRegex(binding, r"^[0-9a-f]{64}$")
                sha = ('a' if image == old else 'b') * 40
                passed = image == old or mode.endswith(('_healthy', '_unconfirmed', '_drift'))
                return dispatch.Check(sha, sha, (True,)*8+(passed,), True)
            host.health = health
            host.launch_once = swap
            host.recovery_ready = lambda *args: not mode.endswith('_occupied')
            def inventory():
                if self.sent and self.sent[-1] == new and not mode.endswith('_drift'):
                    return replace(self.actual, running='b'*40, active='b'*40)
                return self.actual
            host.inventory = inventory
            if signed:
                from scripts import release_witness_policy as policy
                from test_release_witness import signed_peer
                # Independent host facts are fixtures. The command contains only
                # the hash, never a request, health result, grant or signing key.
                captured = []
                build = auto._request
                def remember(*args):
                    req = build(*args)
                    captured.append(replace(req, manifest='8'*64) if mode.endswith('_wrongcopy') else req)
                    return req
                self.enterContext(patch.object(auto, '_request', remember))
                independent = SimpleNamespace(operations=lambda: self.state, machines=host.machines,
                                              running_image=host.running_image, health=health,
                                              request=lambda: captured[0], recovery_ready=host.recovery_ready)
                if mode.endswith('_disagree'):
                    independent.health = lambda *a: dispatch.Check('b'*40, 'b'*40, (True,)*9, True)
                def enroll_peer(path):
                    return policy.enrolled_store(path, independent, env, ())
                self.connections = []
                host.witness = fence.authority = self.enterContext(signed_peer(
                    self.root2/'independent', fence.authority.read(), enroll_peer, self.connections))
            if mode.endswith('_healthy'):
                before = host.witness.read()
                with closing(sqlite3.connect(legacy)) as db:
                    for scope, phase, ticket in [('work', 'closed', 'ticket'),
                            ('retired:' + '0'*32, 'closed', 'ticket'),
                            (retired, 'held', 'ticket'), (retired, 'uncertain', 'ticket'),
                            (retired, 'closed', 'changed'), (retired, 'closed', 'ticket')]:
                        db.execute('UPDATE identity SET scope=?', (scope,))
                        db.execute('UPDATE claims SET c6=?, c2=?', (phase, ticket))
                        db.commit()
                        if (scope, phase, ticket) != (retired, 'closed', 'ticket'):
                            self.assertIs(await dispatch.supervise(host, env), dispatch.Result.STOPPED)
                for bad in (dict(RESIDENT_ROUTE='feature'), dict(GITHUB_RUN_ATTEMPT='2'),
                            dict(PERSISTENT_VOLUME='other')):
                    self.assertIs(await dispatch.supervise(host, dict(env, **bad)), dispatch.Result.STOPPED)
                with patch.dict(self.api['/actions/runs/555'], conclusion='failure'):
                    self.assertIs(await dispatch.supervise(host, env), dispatch.Result.STOPPED)
                with patch.dict(release.gates, cost=False):
                    self.assertIs(await dispatch.supervise(host, env), dispatch.Result.STOPPED)
                self.assertEqual(host.witness.read(), before)
                self.assertFalse(self.sent or self.tags)
            result = await dispatch.supervise(host, env)
            if signed and mode.endswith('_lost'):
                # The transport changed the simulated machine but lost its
                # response. Reopen from local facts, never resend or infer success.
                path = self.root2/'independent'/'mark.db'
                store = enroll_peer(path)
                prior = store.apply('read', {})
                self.assertEqual(prior['phase'], 'uncertain')
                binding = dispatch.request_digest(captured[0], dispatch.images(auto._approval()))
                with self.assertRaises(ValueError):
                    store.apply('send', dict(old=prior, release=binding))
                with patch.dict(release.gates, approval_current=False), self.assertRaises(ValueError):
                    enroll_peer(path)
                self.assertEqual(store.apply('read', {}), prior)
            if result in (dispatch.Result.HEALTHY, dispatch.Result.RECOVERED):
                self.assertIs(await dispatch.supervise(host, env), dispatch.Result.STOPPED)
            return result

        if mode.endswith('_ok'):
            # All of these must fail before opening a listener or taking a second claim.
            for extra in (dict(RESIDENT_ROUTE='feature'), dict(GITHUB_RUN_ATTEMPT='2'),
                          dict(GITHUB_SHA='f'*40), dict(REQUEST='emergency'), dict(PERSISTENT_VOLUME='other'),
                          dict(GITHUB_EVENT_NAME='workflow_dispatch', REQUEST='emergency')):
                self.assertIs(await auto.handoff(host, dict(env, **extra), dispatch=stub), auto.Outcome.STOPPED)
            for name in ('approval_current', 'production_protected', 'range_authorized', 'single_machine',
                         'independent_coverage', 'cost', 'rollback', 'review_passed'):
                release.gates[name] = False
                self.assertIs(await auto.handoff(host, env, dispatch=stub), auto.Outcome.STOPPED)
                release.gates[name] = True
            with patch.object(auto, '_approval', return_value=(trust, *authority._material()[1:])):
                self.assertIs(await auto.handoff(host, env, dispatch=stub), auto.Outcome.STOPPED)
            self.assertEqual(fence.authority.read().phase, 'held')
            self.assertFalse(self.sent or self.tags)
        with patch.object(backup_runtime, 'verified_backup_bytes',
                          wraps=backup_runtime.verified_backup_bytes) as audit:
            result = await auto.handoff(host, env, dispatch=stub)
        if mode.endswith('_ok'):
            self.assertEqual(len(proofs), 2)
            self.assertEqual(sum(c.args == (self.normal,) for c in audit.call_args_list), 2)
            self.assertFalse(self.staged.parent.exists())
            self.assertEqual((self.normal/'stores'/'squad_plans.json').stat().st_ino, self.inode)
            self.assertEqual(backup_runtime.completed_backups(self.normal.parent), [self.normal])
        if fence.authority.read().phase == 'uncertain':
            self.assertIs(await auto.handoff(host, env, dispatch=stub), auto.Outcome.STOPPED)
        return result

    async def pinned(self, case, expected, count):
        outcome, _ = await self.job('direct_shadow_auto_pinned_'+case)
        self.assertIs(outcome, expected)
        self.assertEqual(self.sent, [dispatch._image('b'*40,'2'*64),dispatch._image('a'*40,'1'*64)][:count])
        phase = 'closed' if expected in (dispatch.Result.HEALTHY, dispatch.Result.RECOVERED) else 'uncertain'
        if case in ('unconfirmed', 'signedpeer_wrongcopy', 'signedpeer_disagree', 'signedpeer_different_peer'):
            # Denying terminal evidence closes the channel. Check both durable copies.
            import sqlite3
            from contextlib import closing
            with self.fence._transaction() as db:
                self.assertEqual(self.fence._latest(db)[-1], phase)
            peer = self.root2/'independent'/'mark.db'
            with closing(sqlite3.connect(peer.as_uri()+'?mode=ro', uri=True)) as db:
                body, = db.execute('SELECT record FROM highwater').fetchone()
                self.assertEqual(json.loads(body)['phase'], phase)
        else:
            self.assertEqual(self.fence.authority.read().phase, phase)
        self.assertIsNone(self.probe.confirmed)
        self.report.assert_not_awaited()

    async def test_pinned_no_unreserved_entry(self):
        self.assertFalse(hasattr(dispatch, 'run'))
        with self.assertRaises(TypeError):
            await dispatch._run_reserved(object(), {})

    async def test_pinned_signed_witness_success(self):
        await self.pinned('signedpeer_healthy', dispatch.Result.HEALTHY, 1)
        self.assertEqual(len(self.connections), 2)

    async def test_pinned_signed_witness_recovery(self):
        await self.pinned('signedpeer_failed', dispatch.Result.RECOVERED, 2)
        self.assertEqual(len(self.connections), 3)

    async def test_pinned_signed_witness_disagrees_on_copy(self):
        await self.pinned('signedpeer_wrongcopy', dispatch.Result.RECONCILE, 0)

    async def test_pinned_signed_witness_restart_on_lost_reply(self):
        await self.pinned('signedpeer_lost', dispatch.Result.RECONCILE, 1)
        self.assertEqual(len(self.connections), 1)

    async def test_pinned_signed_witness_changed_peer_after_update(self):
        await self.pinned('signedpeer_different_peer', dispatch.Result.RECONCILE, 1)
        self.assertEqual(len(self.connections), 2)

    async def test_pinned_signed_witness_disagrees_on_failure(self):
        await self.pinned('signedpeer_disagree', dispatch.Result.RECONCILE, 1)

    async def test_pinned_success(self):
        await self.pinned('healthy', dispatch.Result.HEALTHY, 1)

    async def test_pinned_healthy_without_independent_terminal_receipt(self):
        await self.pinned('unconfirmed', dispatch.Result.RECONCILE, 1)

    async def test_pinned_runtime_drift_at_close(self):
        await self.pinned('drift', dispatch.Result.RECONCILE, 1)

    async def test_pinned_voice_changes_in_transport(self):
        await self.pinned('late_voice', dispatch.Result.RECONCILE, 0)

    async def test_pinned_revoke_in_transport(self):
        await self.pinned('late_revoke', dispatch.Result.RECONCILE, 0)

    async def test_pinned_agent_gone_in_transport(self):
        await self.pinned('late_agent', dispatch.Result.RECONCILE, 0)

    async def test_pinned_backup_drift_in_transport(self):
        await self.pinned('late_archive', dispatch.Result.RECONCILE, 0)

    async def test_pinned_recovery(self):
        await self.pinned('failed', dispatch.Result.RECOVERED, 2)

    async def test_pinned_lost_result(self):
        await self.pinned('lost', dispatch.Result.RECONCILE, 1)

    async def test_pinned_recovery_denied(self):
        await self.pinned('denied', dispatch.Result.RECONCILE, 1)

    async def test_pinned_recovery_occupancy(self):
        await self.pinned('occupied', dispatch.Result.RECONCILE, 1)

    async def test_automatic_exact_release(self):
        outcome, stats = await self.job('direct_shadow_auto_ok')
        self.assertIs(outcome, auto.Outcome.SUBMITTED)
        self.assertEqual(stats, [1,0,1,4])
        request, = self.sent
        self.assertEqual((request.attempt, request.target, request.route, request.manifest),
                         ('123.1', 'b'*40, 'image', auto.hashlib.sha256((self.normal/'manifest.json').read_bytes()).hexdigest()))
        self.assertEqual(self.fence.authority.read().phase, 'uncertain')
        self.assertIsNone(self.probe.confirmed)
        self.report.assert_not_awaited()
        self.assertEqual(len(self.tags), 1)
        self.assertEqual(self.live.fetch.await_count, 2)

    async def test_automatic_image_failure_and_separate_code_rollback(self):
        # A failed synthetic candidate commits live state before exiting.
        # Reopen with the previous reader, never rewind the database.
        import sys
        import sqlite3
        from contextlib import closing
        self.db.execute('CREATE TABLE credits (event TEXT PRIMARY KEY, exp INTEGER, notified INTEGER)')
        self.db.commit()
        outcome, _ = await self.job('direct_shadow_auto_failure')
        self.assertIs(outcome, auto.Outcome.SUBMITTED)
        request, = self.sent
        path = 'community_stats.sqlite3'
        failed = subprocess.run([sys.executable, '-I', '-B', '-c',
            'import sqlite3,sys; db=sqlite3.connect(sys.argv[1]); '
            'db.execute("INSERT INTO credits VALUES (?,?,?)", ("event", 5, 1)); '
            'db.commit(); db.close(); sys.exit(7)', str(self.root/path)],
            env={'LC_ALL':'C'}, timeout=5)
        self.assertEqual(failed.returncode, 7)
        with self.assertRaises(ValueError):
            request.verify_previous(self.machines, replace(self.actual, running=request.target))
        with self.assertRaises(ValueError):
            request.verify_previous(self.machines * 2, self.actual)
        with patch.dict(self.machines[0]['config']['mounts'][0], volume='other'), self.assertRaises(ValueError):
            request.verify_previous(self.machines, self.actual)
        # Simulated host rollback evidence, no Fly API or authority to retry.
        request.verify_previous(self.machines, self.actual)
        with closing(sqlite3.connect((self.normal/'stores'/path).as_uri()+'?mode=ro&immutable=1', uri=True)) as copy:
            self.assertEqual(copy.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
            self.assertEqual(copy.execute('SELECT * FROM credits').fetchall(), [])
        with closing(sqlite3.connect(self.root/path)) as current:
            self.assertEqual(current.execute('INSERT OR IGNORE INTO credits VALUES (?,?,?)',
                                             ('event', 5, 1)).rowcount, 0)
            self.assertEqual(current.execute('SELECT * FROM credits').fetchall(), [('event', 5, 1)])
        self.assertEqual(self.fence.authority.read().phase, 'uncertain')
        with self.assertRaises(ValueError):
            self.fence.reconcile()
        self.fence.authority.terminal = True
        self.fence.reconcile()
        self.assertEqual(self.fence.authority.read().phase, 'closed')
        with self.assertRaises(ValueError):
            self.fence.claim(self.state.release)

    async def test_automatic_replayed_lock_attestation(self):
        outcome, _ = await self.job('direct_shadow_auto_replay')
        self.assertIs(outcome, auto.Outcome.UNCERTAIN)
        self.assertFalse(self.sent)
        self.assertEqual(self.fence.authority.read().phase, 'uncertain')

    async def test_automatic_revoked_controller_never_submits(self):
        outcome, _ = await self.job('direct_shadow_auto_unplug')
        self.assertIs(outcome, auto.Outcome.STOPPED)
        self.assertFalse(self.sent)
        self.assertEqual(self.fence.authority.read().phase, 'held')
        self.assertTrue(self.staged.is_dir())
        self.assertFalse(self.normal.exists())

    async def test_automatic_never_overwrites_a_backup(self):
        outcome, _ = await self.job('direct_shadow_auto_collision')
        self.assertIs(outcome, auto.Outcome.STOPPED)
        self.assertEqual((self.normal/'keep').read_bytes(), b'prior')
        self.assertTrue(self.staged.is_dir())
        self.assertFalse(self.sent)

    async def test_automatic_lost_reply_not_retried(self):
        outcome, _ = await self.job('direct_shadow_auto_lost')
        self.assertIs(outcome, auto.Outcome.UNCERTAIN)
        self.assertEqual(len(self.sent), 1)

    async def test_automatic_late_occupancy_stops(self):
        outcome, _ = await self.job('direct_shadow_auto_active')
        self.assertIs(outcome, auto.Outcome.UNCERTAIN)
        self.assertFalse(self.sent)

    async def test_automatic_plan_changes_after_seal(self):
        outcome, _ = await self.job('direct_shadow_auto_plan')
        self.assertIs(outcome, auto.Outcome.UNCERTAIN)
        self.assertFalse(self.sent)

    def test_automatic_preserves_original_deadline(self):
        sample = machine.Window(0, 1, 3, 4, None, 4, 99, ())
        self.assertEqual(auto._deadline(sample), 4 + auto.REPLY_WINDOW)
        self.assertEqual(auto._deadline(replace(sample, restored=298, sample=299)), 300)
        with self.assertRaises(ValueError):
            auto._deadline(replace(sample, sample=3+auto.REPLY_WINDOW))

    async def test_automatic_expiry_at_send(self):
        outcome, _ = await self.job('direct_shadow_auto_expired')
        self.assertIs(outcome, auto.Outcome.UNCERTAIN)
        self.assertFalse(self.sent)

    def test_automatic_shorter_identity_or_grant_caps_send(self):
        window = machine.Window(95, 96, 99, 100, None, 1000, 1001, ())
        fields = dict(target='a', machine='b', attempt='1.1', plan='c', running='d', active='d', image='e')
        for identity_exp, grant_exp in ((1001, 1030), (1030, 1001)):
            fence = Mock(start=95, created=995, grant=Mock(expires=grant_exp))
            with patch.object(auto, 'time') as clock:
                clock.monotonic.return_value, clock.time.return_value = 100.25, 1000.25
                req = auto._request(replace(window, expires=identity_exp), fence, fields, 'image', 'x', 'vol')
                self.assertEqual((req.deadline, req.expires), (101, 1001))
                req.require_fresh()
                for mono, wall in ((101, 1000.5), (100.5, 1001), (102, 1002), (100.5, 1000)):
                    clock.monotonic.return_value, clock.time.return_value = mono, wall
                    with self.assertRaises(ValueError):
                        req.require_fresh()

    async def test_automatic_withdrawn_at_backup(self):
        outcome, _ = await self.job('direct_shadow_auto_withdraw')
        self.assertIs(outcome, auto.Outcome.STOPPED)
        self.assertFalse(self.sent)
        self.assertEqual(self.fence.authority.read().phase, 'held')

    def test_automatic_budget_before_writing(self):
        from scripts import backup_runtime
        with patch.object(backup_runtime, 'checked_usage', return_value=Mock(total=10**8, free=17_000_000)):
            with self.assertRaisesRegex(ValueError, 'reserve'):
                backup_runtime.backup(self.root, 'b'*40, environ={}, observation='a'*64)
            self.assertFalse(list((self.root/'release_backups').iterdir()))
            with self.assertRaises(ValueError):
                backup_runtime.backup(self.root, 'b'*40, observation='a'*64, prune_if_needed=True)

    async def test_automatic_corrupt_normal_backup(self):
        outcome, _ = await self.job('direct_shadow_auto_backup')
        self.assertIs(outcome, auto.Outcome.STOPPED)
        self.assertFalse(self.sent)

    async def start_shadow(self):
        from core import voice_shadow
        self.enterContext(patch.dict(os.environ, DRINK_DATA_DIR=str(self.root), RESIDENT_SEARCH='0'))
        self.enterContext(patch.object(voice_shadow, '_DATA', self.root))
        self.enterContext(patch.object(voice_shadow, '_APP', self.root))
        monitor = self.live.monitor
        client = monitor.bot
        client.resident_search = None
        client._reported_release_ready = True
        public(self.bot/'shadow-only', f'{machine._PROTOCOL} {"a"*40} abc {identity.pins(True)[0]}'.encode())
        client._voice_shadow = await voice_shadow.start(monitor)
        self.addAsyncCleanup(client._voice_shadow.close)
        self.tags = []

    async def test_direct_shadow(self):
        self.assertEqual(await self.job('direct_shadow'),
                         ((machine.Readiness.COMPATIBLE, Finding.EMPTY_OBSERVED), [1,0,1,4]))
        self.assertEqual(len(self.tags), 1)
        self.backup.assert_not_awaited()
        self.assertIsNone(self.probe.pair)
        self.assertIsNone(self.probe.confirmed)
        self.report.assert_not_awaited()

    async def test_shadow_wrong_attempt(self):
        await self.shadow_hold('stale')

    async def test_shadow_invalid_archive(self):
        await self.shadow_hold('corrupt')

    async def test_shadow_revoked(self):
        await self.shadow_hold('revoke')

    async def test_shadow_restart(self):
        await self.shadow_hold('restart')

    async def test_shadow_concurrent_manual(self):
        await self.shadow_hold('manual')

    async def test_shadow_version(self):
        await self.shadow_hold('version')

    def test_tag_never_allows_retention(self):
        from scripts import backup_runtime
        with self.assertRaisesRegex(ValueError, 'Invalid observation backup scope'):
            backup_runtime.backup(self.root, 'b'*40, environ={}, observation='a'*64, prune_if_needed=True)
        self.assertFalse((self.root/'release_backups').exists())

    def test_shadow_copy_cannot_displace_a_protected_backup(self):
        from scripts import backup_runtime as writer
        dest = self.root/'release_backups'
        for c in 'abc':
            writer.backup(self.root, c*40, environ={})
        before = writer.completed_backups(dest)
        self.assertEqual(len(before), 3)
        old_limit = writer.next_limit(dest)
        self.enterContext(patch.object(writer, 'checked_usage', return_value=Mock(total=10**8, free=80_000_000)))
        with patch.object(writer, 'checked_usage', return_value=Mock(total=10**8, free=15_000_000)):
            with self.assertRaisesRegex(ValueError, 'reserve'):
                writer.backup(self.root, 'd'*40, environ={}, observation='a'*64)
        copy, _ = writer.backup(self.root, 'd'*40, environ={}, observation='a'*64)
        self.assertEqual(copy.parent, dest/writer.OBSERVATION_DIR)
        with self.assertRaises(FileExistsError):
            writer.backup(self.root, 'e'*40, environ={}, observation='b'*64)
        after = writer.completed_backups(dest)
        self.assertEqual(before, after)
        self.assertEqual(writer.next_limit(dest), old_limit)
        self.assertEqual(writer.checked_candidates(after, 0, 1, old_limit, mandatory=False), ([], 0))
        self.assertTrue(all(writer.verified_backup_bytes(path) > 0 for path in before))

    def test_comparison_accounts_for_wal_and_space_loss_before_publish(self):
        from scripts import backup_runtime as writer
        self.assertEqual(self.db.execute('PRAGMA journal_mode=WAL').fetchone(), ('wal',))
        self.db.execute('PRAGMA wal_autocheckpoint=0')
        self.db.execute('CREATE TABLE payload AS SELECT zeroblob(3000000) AS value')
        self.db.commit()
        self.assertGreater((self.root/'community_stats.sqlite3-wal').stat().st_size, 3_000_000)
        dest = self.root/'release_backups'/writer.OBSERVATION_DIR
        low = Mock(total=100_000_000, free=17_113_584)
        with patch.object(writer, 'checked_usage', return_value=low):
            with self.assertRaisesRegex(ValueError, 'reserve'):
                writer.backup(self.root, 'd'*40, environ={}, observation='a'*64)
        self.assertFalse(dest.exists())
        with patch.object(writer, 'checked_usage', side_effect=[Mock(total=100_000_000, free=80_000_000), low]):
            with self.assertRaisesRegex(RuntimeError, 'incomplete'):
                writer.backup(self.root, 'd'*40, environ={}, observation='a'*64)
        self.assertTrue(dest.is_dir())
        self.assertEqual(writer.completed_backups(dest), [])
        self.assertEqual(len(list(dest.glob('*/.pending'))), 1)

    async def shadow_hold(self, mode):
        (_, finding), calls = await self.job('direct_shadow_' + mode)
        self.assertIs(finding, Finding.UNKNOWN)
        self.assertEqual(len(self.tags), 1)
        self.assertEqual(calls[1], 1)
        self.assertIsNone(self.probe.confirmed)

    async def test_bot_shadow_lifecycle(self):
        from bot import Bot
        from core import voice_shadow
        self.configure()
        self.enterContext(patch.object(voice_shadow, '_DATA', self.root))
        self.enterContext(patch.object(voice_shadow, '_APP', self.root))
        self.enterContext(patch.dict(os.environ, dict(FLY_APP_NAME='con9sole-bartender',
                          DRINK_DATA_DIR=str(self.root),
                          APP_COMMIT='a'*40, FLY_MACHINE_ID='abc', REQUIRE_PERSISTENT_DATA='0')))
        self.enterContext(patch('core.voice_probe_ipc.start_probe', new=AsyncMock(return_value=self.probe)))
        self.enterContext(patch.object(self.probe, 'close', new=AsyncMock()))
        self.enterContext(patch.object(Bot, 'load_extension', new=AsyncMock()))
        path = self.bot/'shadow.sock'
        for marker in ('', 'wrong', 'valid', 'occupied'):
            if marker == 'wrong':
                public(self.bot/'shadow-only', b'wrong')
            if marker == 'valid':
                public(self.bot/'shadow-only', f'{machine._PROTOCOL} {"a"*40} abc {identity.pins(True)[0]}'.encode())
            if marker == 'occupied':
                public(path, b'unrelated')
            async with Bot() as client:
                client.command_sync.sync = AsyncMock()
                await client.setup_hook()
                self.assertIs(client._voice_probe, self.probe)
                self.assertEqual(client._voice_shadow is not None, marker == 'valid')
                if marker == 'valid':
                    self.assertTrue(path.is_socket())
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            if marker == 'occupied':
                self.assertEqual(path.read_bytes(), b'unrelated')
            else:
                self.assertFalse(path.exists())

    async def test_direct_pinned_job_no_mac(self):
        self.assertEqual(await self.job('direct'),
                         ((machine.Readiness.COMPATIBLE, Finding.EMPTY_OBSERVED), [1,0,1,4]))
        self.backup.assert_awaited_once()
        self.report.assert_not_awaited()
        self.assertIsNone(self.probe.confirmed)

    async def test_direct_failed_exec_no_oidc_or_backup(self):
        result, stats = await self.job('direct_fail')
        self.assertEqual(stats, [0,1,1,1])
        self.assertIs(result[1], Finding.UNKNOWN)
        self.backup.assert_not_awaited()

    async def test_direct_signed_grant_removed_after_backup(self):
        result, stats = await self.job('direct_withdraw')
        self.assertTrue(self.withdrawn)
        self.assertEqual(stats, [1,1,1,4])
        self.assertIs(result[1], Finding.UNKNOWN)
        self.backup.assert_awaited_once()

    async def test_direct_new_main_after_backup(self):
        result, stats = await self.job('direct_advanced')
        self.assertTrue(self.withdrawn)
        self.assertEqual(stats, [1,1,1,4])
        self.assertIs(result[1], Finding.UNKNOWN)
        self.backup.assert_awaited_once()

    async def test_direct_lost_after_backup(self):
        result, stats = await self.job('direct_drop')
        self.assertEqual(stats, [1,1,1,4])
        self.assertIs(result[1], Finding.UNKNOWN)
        self.backup.assert_awaited_once()

    async def test_direct_revoke_before_last_receipt_fails_both_ends(self):
        result, stats = await self.job('direct_revoke')
        self.assertTrue(self.withdrawn)
        self.assertEqual(stats, [1,1,1,4])
        self.assertIs(result[1], Finding.UNKNOWN)
        self.backup.assert_awaited_once()

    async def test_direct_legacy_stops_before_claim(self):
        forbidden = Mock(side_effect=AssertionError)
        for actual, status in ((replace(self.actual, protocol='v2'), machine.Readiness.LEGACY),
                               (None, machine.Readiness.HOLD)):
            result = await direct.observe(lambda:actual, forbidden, forbidden, forbidden, forbidden, forbidden)
            self.assertEqual(result, (status, Finding.UNKNOWN))
        forbidden.assert_not_called()

    async def test_direct_unverified_evidence_before_claim(self):
        forbidden = Mock(side_effect=AssertionError)
        self.state.release.gates['independent_coverage'] = False
        result = await direct.observe(lambda:self.actual, forbidden, forbidden, forbidden,
                                      lambda:self.state, forbidden)
        self.assertEqual(result, (machine.Readiness.HOLD, Finding.UNKNOWN))
        forbidden.assert_not_called()

    async def test_direct_no_exec_permission(self):
        self.assertEqual(await self.job('no_exec'), ((machine.Readiness.HOLD, Finding.UNKNOWN), [0,1,0]))
        self.backup.assert_not_awaited()

    def test_direct_frame_order_bound(self):
        self.assertEqual(direct.bridge.unpack(b'0:YQ==', 0), b'a')
        for frame in (b'3:YQ==', b'0:', b'0:YQ===', b'0:' + b'YQ=='*9000):
            with self.assertRaises(ValueError):
                direct.bridge.unpack(frame, 0)

    async def test_pinned_job_to_controller_to_bot(self):
        self.assertEqual(await self.job('match'),
                         ((machine.Readiness.COMPATIBLE, Finding.EMPTY_OBSERVED), [1,0,1]))
        self.backup.assert_awaited_once()
        self.report.assert_not_awaited()
        self.assertIsNone(self.probe.confirmed)
        self.assertEqual(self.run_read.call_count, 2)

    async def test_timeout_during_handshake_marks_job_failed(self):
        self.assertEqual(await self.job('timeout'), [0,1,1])
        self.backup.assert_not_awaited()

    async def test_close_during_handshake_marks_job_failed(self):
        self.assertEqual(await self.job('closed'), [0,1,1])
        self.backup.assert_not_awaited()

    async def test_run_ended_before_last_readback_stops_ack(self):
        self.assertEqual(await self.job('ended'),
                         ((machine.Readiness.COMPATIBLE, Finding.UNKNOWN), [1,1,1]))
        self.assertEqual(self.run_read.call_count, 2)
        self.backup.assert_awaited_once()

    async def test_no_route_enrolled_never_asks_for_token(self):
        self.assertEqual(await self.job('unenrolled'),
                         ((machine.Readiness.HOLD, Finding.UNKNOWN), [0,1,0]))
        self.backup.assert_not_awaited()

    async def test_changed_workload_leaf_stops_before_issue(self):
        (_, finding), calls = await self.job('different_peer')
        self.assertIs(finding, Finding.UNKNOWN)
        self.assertEqual(calls, [0,1,1])
        self.run_read.assert_not_called()
        self.backup.assert_not_awaited()

    async def test_revoke_workload_identity_during_backup(self):
        self.assertEqual(await self.job('revoked'),
                         ((machine.Readiness.COMPATIBLE, Finding.UNKNOWN), [1,1,1]))
        self.assertTrue((self.ctrl/'withdrawn.crt').is_file())
        self.assertEqual(self.live.fetch.await_count, 1)

    async def test_changed_profile_never_asks_for_token(self):
        self.assertEqual(await self.job('different_profile'),
                         ((machine.Readiness.HOLD, Finding.UNKNOWN), [0,1,0]))
        self.backup.assert_not_awaited()

    async def test_other_job_attempt_cannot_pass(self):
        self.assertEqual(await self.job('wrong_attempt'),
                         ((machine.Readiness.COMPATIBLE, Finding.UNKNOWN), [1,1,1]))
        self.backup.assert_not_awaited()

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
        out = subprocess.check_output([self.node, '-e', probe, workload.audience(b'test packet')],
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
        self.node = Path(shutil.which('node'))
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

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # One disposable pair of enrolled hosts for this suite. Only the
        # synthetic TLS material is reusable, never a signer or a receipt.
        base = Path(cls.enterClassContext(tempfile.TemporaryDirectory(dir='/tmp'))).resolve()
        cls.client_tls, cls.server_tls = base/'client', base/'server'
        cls.client_tls.mkdir(0o700)
        cls.server_tls.mkdir(0o700)
        with patch.object(identity, '_CONTROLLER', cls.client_tls), patch.object(identity, '_BOT', cls.server_tls):
            client = enroll.provision_tls(False)
            bot = enroll.provision_tls(True)
            enroll.enroll_peer(False, (cls.server_tls/'local.crt').read_bytes(), bot)
            enroll.enroll_peer(True, (cls.client_tls/'local.crt').read_bytes(), client)
            enroll.provision_tls(False, workload=True)
            cls.client_pins, cls.server_pins = identity.pins(False), identity.pins(True)

    def configure(self, *, workload_leaf=False):
        # Each case can revoke or replace its own leaves without affecting
        # the next. Never copy a directory, socket, counter or approval.
        for source, target in ((self.client_tls, self.ctrl), (self.server_tls, self.bot)):
            names = ('local.crt', 'peer.crt', 'local.key')
            if workload_leaf and source == self.client_tls:
                names += ('workload.crt', 'workload.key')
            for name in names:
                setup._create(target/name, (source/name).read_bytes())
        self.assertEqual(identity.pins(False), self.client_pins)
        self.assertEqual(identity.pins(True), self.server_pins)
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

    @classmethod
    def issuer(cls, node):
        # One disposable issuer per suite. Every challenge still gets a
        # fresh signature. No key material on disk or listener on a port.
        if not hasattr(cls, '_issuer'):
            client, child = socket.socketpair()
            cls.addClassCleanup(client.close)
            with child:
                proc = subprocess.Popen([node, '-e', _LAB], env={'LC_ALL': 'C'},
                                        stdin=child, stdout=child)
            cls.addClassCleanup(proc.wait, timeout=5)
            cls.addClassCleanup(proc.kill)
            client.settimeout(6)
            cls._issuer = client
            cls.addClassCleanup(delattr, cls, '_issuer')
        return cls._issuer

    def sign(self, rows):
        channel = self.issuer(self.node)
        channel.sendall(json.dumps(rows).encode() + b'\n')
        with channel.makefile('rb') as reply:
            key, tokens = json.loads(reply.readline(1024 * 1024))
        self.assertEqual(len(tokens), len(rows))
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
