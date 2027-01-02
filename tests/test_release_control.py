"""Use the ordinary CLI, signed policy and real fence. No production credentials or calls."""
from base64 import b64encode
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
from io import StringIO
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from scripts import release_admission as admission, release_control as remote
from scripts import voice_fence as lock
import test_release_admission as fixtures

_transport = remote._exchange


class EnrollmentPathTests(unittest.TestCase):
    def test_fixed_physical_host_path(self):
        base = Path('/private/etc' if sys.platform == 'darwin' else '/etc')
        self.assertEqual(remote._INSTALL, base/'con9sole-release/authority.json')
        self.assertEqual(base.resolve(strict=True), base)

    def test_alternate_root_or_link_cannot_supply_authority(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            folder = base/'fixed'
            path = folder/'authority.json'
            with patch.object(remote, '_INSTALL', path):
                self.assertIsNone(remote._enrollment())
                actual = base/'other'
                actual.mkdir()
                (actual/path.name).write_bytes(b'{}')
                folder.symlink_to(actual, target_is_directory=True)
                with self.assertRaises(ValueError):
                    remote._enrollment()
                folder.unlink()
                folder.mkdir()
                path.symlink_to(actual/path.name)
                with self.assertRaises(ValueError):
                    remote._enrollment()
                path.unlink()
                path.write_bytes(b'{}')
                path.chmod(0o666)
                with self.assertRaises(ValueError):
                    remote._enrollment()


class ControlTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.AdmissionTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.env = fixture.env
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.host = fixture.host
        self.fence = self.host.fence
        self.issue = self.root / 'issuer'
        self.actor = self.root / 'attestor'
        self.keys = []
        for name in (self.issue, self.actor):
            subprocess.run(['/usr/bin/ssh-keygen','-q','-t','ed25519','-N','','-f',name],
                           check=True, timeout=5, env={'LC_ALL':'C'})
            self.keys.append(' '.join(name.with_suffix('.pub').read_text().split()[:2]))
        self.trust = remote.Trust('abc', self.fence.grant.generation, *self.keys)
        self.enterContext(patch.object(remote, '_enrollment', return_value=self.trust))
        self.live = self.enterContext(patch.object(remote.history, '_read_github'))
        self.bridge = self.enterContext(patch.object(remote, '_exchange', side_effect=self.exchange))
        self.packet = self.approve()
        self.calls = []
        self.operations = []

    def test_exact_exec_only_and_no_fallback(self):
        response = MagicMock()
        response.status = 200
        response.geturl.return_value = 'https://api.machines.dev/v1/apps/con9sole-bartender/machines/abc/exec'
        response.read.return_value = b'{"exit_code":0,"stdout":"verified-transport"}'
        with patch.object(remote.urllib.request,'build_opener') as opener, patch.dict(os.environ, {}, clear=True):
            opener.return_value.open.return_value.__enter__.return_value = response
            os.environ['FLY_API_TOKEN'] = 'forbidden-test-placeholder'
            with self.assertRaises(KeyError):
                _transport('abc', b'{}')
            opener.return_value.open.assert_not_called()
            os.environ['C9_RELEASE_READBACK_EXEC'] = 'scope-only-test-placeholder'
            self.assertEqual(_transport('abc', b'{}'), b'verified-transport')
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, response.geturl.return_value)
            self.assertEqual(remote._parse(request.data), dict(command=remote._COMMAND, stdin='{}', timeout=5))
            for bad in (b'{}', b'{"exit_code":1}', b'{"exit_code":false,"stdout":"bad"}',
                        b'{"exit_code":0,"stdout":"bad","stderr":"failure"}'):
                response.read.return_value = bad
                with self.assertRaises((KeyError,ValueError)):
                    _transport('abc', b'{}')

    @staticmethod
    def sign(name, purpose, raw):
        return subprocess.run(['/usr/bin/ssh-keygen','-Y','sign','-f',name,'-n',purpose],
                              input=raw, capture_output=True, check=True, timeout=5,
                              env={'LC_ALL':'C','SSH_ASKPASS_REQUIRE':'never'}).stdout

    def approve(self, **changes):
        evidence = asdict(self.host.evidence)
        evidence['runner'].pop('RUNNER_TEMP')
        evidence['runner'].pop('RESIDENT_BEFORE')
        evidence['runner'].pop('RESIDENT_ENABLED')
        obj = dict(grant=asdict(self.fence.grant), evidence=evidence, commits=list(self.host.approved_commits),
                   ci_attempt=1, route=self.host.route)
        obj.update(changes)
        proof = self.sign(self.issue, remote._POLICY, remote._raw(obj))
        return dict(mandate=obj, signature=b64encode(proof).decode('ascii'))

    def exchange(self, machine, request):
        self.assertEqual(machine, 'abc')
        self.calls.append(remote._parse(request))
        operation = self.operations.pop(0)
        return remote.respond(request, self.trust, lambda:self.packet, self.fence,
                              lambda purpose, raw:self.sign(self.actor, purpose, raw),
                              authorized_context=lambda:operation)

    def cli(self, stage, ok=True):
        context = remote._context(self.env, stage)
        self.operations = [dict(context, operation='read') for _ in range(3)]
        if stage == 'seal':
            self.operations.append(dict(context, operation='seal'))
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = admission.main([stage], self.env)
        self.assertEqual(status, 0 if ok else 1, stage)
        self.assertEqual(err.getvalue(), '' if ok else 'Release admission unavailable\n')
        if not ok or stage != 'inspect':
            self.assertEqual(out.getvalue(), '')
        return out.getvalue().strip()

    def test_full_path_binds_one_seal(self):
        self.env['BOUND_SCOPE'] = self.cli('inspect')
        self.assertTrue(self.env['BOUND_SCOPE'].startswith('bound-'))
        for stage in ('check','route','backup','seal'):
            self.cli(stage)
        self.assertEqual(self.live.call_count,5)
        self.assertEqual(self.fence.authority.read().phase, 'uncertain')
        self.cli('seal', False)
        self.assertEqual([r['operation'] for r in self.calls].count('seal'),1)
        self.assertEqual(len({r['nonce'] for r in self.calls}),len(self.calls))

    def test_wrong_role_and_tampering(self):
        raw = remote._raw(self.packet['mandate'])
        for key, purpose in ((self.actor,remote._POLICY),(self.issue,'con9sole.machine-observation.approval.v1')):
            self.packet['signature'] = b64encode(self.sign(key,purpose,raw)).decode('ascii')
            self.cli('inspect',False)
        self.packet = self.approve()
        self.packet['mandate']['route'] = 'image'
        self.cli('inspect',False)
        self.packet = self.approve(commits=[])
        self.cli('inspect',False)
        self.assertEqual(self.fence.authority.read().phase,'held')

    def test_unexpected_phase_cannot_consume_lock(self):
        context = remote._context(self.env, 'seal')
        self.operations = [dict(context, operation='read')]
        request = dict(context, operation='seal', nonce='a'*32, expected=lock._digest(self.packet))
        with self.assertRaises(ValueError):
            self.exchange('abc', remote._raw(request))
        self.assertEqual(self.fence.authority.read().phase, 'held')

    def test_replay_revocation_and_drift(self):
        original = self.approve()
        responses = []
        def replay(*args):
            if not responses:
                responses.append(self.exchange(*args))
            return responses[0]
        self.bridge.side_effect = replay
        self.cli('inspect',False)
        self.bridge.side_effect = self.exchange
        self.live.side_effect = ValueError
        self.cli('inspect',False)
        self.live.side_effect = None
        self.env['BOUND_SCOPE'] = self.cli('inspect')
        self.packet = self.approve(ci_attempt=2)
        self.cli('seal',False)
        self.packet = original
        self.fence.authority.path.unlink()
        self.cli('seal',False)
        self.assertFalse(any(r['operation']=='seal' for r in self.calls))

    def test_lost_response_stays_sealed(self):
        self.env['BOUND_SCOPE'] = self.cli('inspect')
        def lost(*args):
            result = self.exchange(*args)
            if self.calls[-1]['operation']=='seal':
                raise TimeoutError
            return result
        self.bridge.side_effect = lost
        self.cli('seal',False)
        self.assertEqual(self.fence.authority.read().phase,'uncertain')
        self.cli('seal',False)
        self.assertEqual([r['operation'] for r in self.calls].count('seal'),1)
        self.fence.require_sealed(self.host.evidence)
        self.fence.authority.path.unlink()
        with self.assertRaises(FileNotFoundError):
            self.fence.require_sealed(self.host.evidence)
