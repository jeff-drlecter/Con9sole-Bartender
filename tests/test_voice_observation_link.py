"""Two processes over a private socket pair, no account or service involved."""
import asyncio
from contextlib import closing
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

from scripts import voice_observation_authority as auth
from scripts import voice_observation_enrollment as enrollment
from scripts import voice_observation_identity as identity
from scripts import voice_observation_link as link
from scripts import voice_observation_readback as readback
from scripts import voice_observation_setup as setup
from scripts.voice_observation import Finding, Observer
from test_voice_observation import ObservationFixture
from test_voice_observation_authority import inputs

_ENV = {'LC_ALL': 'C', 'PATH': '/usr/bin:/bin', 'SSH_ASKPASS_REQUIRE': 'never'}
_CHILD = """
import asyncio, socket, sys
from pathlib import Path
sys.path.insert(0, 'tests')
from test_voice_observation_link import identity, inputs, link, readback, _ENV
identity._CONTROLLER = Path(sys.argv[1])
readback._environment = lambda: _ENV
evidence = inputs(sys.argv[2])
sock = socket.socket(fileno=int(sys.argv[3]))
print(asyncio.run(link.control(sock, lambda: evidence)).value)
"""


def tool(*args, agent=None):
    env = dict(_ENV, SSH_AUTH_SOCK=str(agent)) if agent else _ENV
    subprocess.run(args, check=True, timeout=5, env=env, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def certificate(directory, name):
    config = directory/'req.cnf'
    config.write_text(f"""[req]
prompt = no
distinguished_name = dn
x509_extensions = ext
[dn]
CN = {name}
[ext]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature
subjectAltName = DNS:{name}
""")
    tool('/usr/bin/openssl', 'ecparam', '-name', 'prime256v1', '-genkey', '-noout',
         '-out', directory/'local.key')
    tool('/usr/bin/openssl', 'req', '-new', '-x509', '-days', '1', '-sha256',
         '-config', config, '-key', directory/'local.key', '-out', directory/'local.crt')
    (directory/'local.key').chmod(0o600)
    (directory/'local.crt').chmod(0o600)


def public(path, raw):
    path.write_bytes(raw)
    path.chmod(0o600)


class LinkTests(ObservationFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir='/tmp'))).resolve()
        self.ctrl, self.bot = root/'ctrl', root/'bot'
        self.enterContext(patch.object(identity, '_CONTROLLER', self.ctrl))
        self.enterContext(patch.object(identity, '_BOT', self.bot))
        setup.initialize()
        self.enterContext(patch.object(readback, '_environment', return_value=_ENV))
        self.bot.mkdir(0o700)
        certificate(self.ctrl, 'controller.con9sole.invalid')
        certificate(self.bot, identity._SERVER)
        public(self.ctrl/'peer.crt', (self.bot/'local.crt').read_bytes())
        public(self.bot/'peer.crt', (self.ctrl/'local.crt').read_bytes())
        key = root/'temporary'
        tool('/usr/bin/ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', key)
        agent = self.ctrl/'signer.sock'
        self.proc = subprocess.Popen(['/usr/bin/ssh-agent', '-D', '-a', agent], env=_ENV,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop_agent)
        for _ in range(100):
            if agent.is_socket() or self.proc.poll() is not None:
                break
            await asyncio.sleep(.01)
        self.assertTrue(agent.is_socket())
        tool('/usr/bin/ssh-add', '-q', key, agent=agent)
        key.unlink()
        public(self.ctrl/'signer.pub', b' '.join(key.with_suffix('.pub').read_bytes().split()[:2]))
        self.dbfile = self.ctrl/'use.sqlite3'
        self.evidence = inputs(self.inspect()['plan_snapshot'])
        self.gate = root/'gate.py'
        # The real command is still spawned on every read. Avoid importing
        # pathlib in each short-lived fixture process. Never cache the reply.
        public(self.gate, b"import sys\nassert sys.argv[1:] == ['status']\n"
               b"with open(__file__[:-3]+'.json','rb') as f: sys.stdout.buffer.write(f.read())\n")
        public(root/'gate.json', json.dumps(self.evidence.lock).encode())
        self.sign_approval()
        self.local = lambda: (self.admin, 'd'*32, 'a'*40)

    def sign_approval(self, namespace=readback._APPROVAL):
        key = self.ctrl.parent/'owner'
        tool('/usr/bin/ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', key)
        public(self.ctrl/'approver.pub', b' '.join(key.with_suffix('.pub').read_bytes().split()[:2]))
        now = int(time.time())
        permit = auth.Permit('f'*32, now, now+120, b'')
        path = self.ctrl/'approval.json'
        public(path, auth._payload(identity.installation(), permit, self.evidence))
        tool('/usr/bin/ssh-keygen', '-Y', 'sign', '-f', key, '-n', namespace, path)
        key.unlink()
        proof = path.with_suffix('.json.sig')
        proof.chmod(0o600)
        proof.replace(self.ctrl/'approval.sig')

    def stop_agent(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait(timeout=3)

    def used(self):
        with closing(sqlite3.connect(self.dbfile)) as db:
            return db.execute('SELECT count(*) FROM observations').fetchone()[0]

    async def receive(self, stream):
        return await link.receive(stream, Observer(), self.local, self.live.monitor, self.cog,
                                  self.inter, self.inspect, self.backup, self.report)

    async def exchange(self):
        client, bot = socket.socketpair()
        return await asyncio.wait_for(asyncio.gather(
            link.control(client, lambda: self.evidence), self.receive(bot)), 10)

    async def separate(self):
        client, bot = socket.socketpair()
        with client:
            worker = await asyncio.create_subprocess_exec(
                sys.executable, '-B', '-c', _CHILD, self.ctrl, self.evidence.plan, str(client.fileno()),
                pass_fds=(client.fileno(),), cwd=Path(__file__).resolve().parents[1], stdout=asyncio.subprocess.PIPE)
        try:
            observed = await asyncio.wait_for(self.receive(bot), 10)
            out, _ = await asyncio.wait_for(worker.communicate(), 10)
            self.assertEqual(worker.returncode, 0)
            return Finding(out.decode().strip()), observed
        finally:
            if worker.returncode is None:
                worker.kill()
                await worker.wait()

    async def test_agent_and_separate_controller_without_button_and_no_replay(self):
        self.assertEqual(await self.separate(), (Finding.EMPTY_OBSERVED,)*2)
        self.assertEqual(self.used(), 1)
        self.assertEqual(await self.separate(), (Finding.UNKNOWN,)*2)
        self.assertEqual(self.live.fetch.await_count, 2)
        self.assertEqual(self.live.query.await_count, 2)
        self.backup.assert_awaited_once()
        self.report.assert_awaited_once()
        self.assertIsNone(self.probe.confirmed)
        self.assertIsNone(self.probe.pair)

    async def test_fresh_enrollment_through_private_report(self):
        root = self.ctrl.parent/'new'
        root.mkdir(0o700)
        self.ctrl, self.bot = root/'ctrl', root/'bot'
        self.enterContext(patch.object(identity, '_CONTROLLER', self.ctrl))
        self.enterContext(patch.object(identity, '_BOT', self.bot))
        setup.initialize()
        self.bot.mkdir(0o700)
        client = enrollment.provision_tls(False)
        bot = enrollment.provision_tls(True)
        with self.assertRaises(ValueError):
            enrollment.provision_tls(False)
        with self.assertRaises(ValueError):
            enrollment.enroll_peer(False, (self.bot/'local.crt').read_bytes(), client)
        with self.assertRaises(ValueError):
            enrollment.enroll_peer(False, (self.ctrl/'local.crt').read_bytes(), client)
        with self.assertRaises(ValueError):
            enrollment.enroll_peer(False, (self.bot/'local.crt').read_bytes()*2, bot)
        self.assertFalse((self.ctrl/'peer.crt').exists())
        enrollment.enroll_peer(False, (self.bot/'local.crt').read_bytes(), bot)
        enrollment.enroll_peer(True, (self.ctrl/'local.crt').read_bytes(), client)
        self.assertEqual(identity.pins(True)[0], identity.pins(False)[0])
        public(root/'gate.py', self.gate.read_bytes())
        public(root/'gate.json', json.dumps(self.evidence.lock).encode())
        with enrollment.signing_session():
            self.sign_approval()
            key = self.ctrl/'approver.pub'
            owner = identity._public(key)
            fingerprint = subprocess.check_output(
                ['/usr/bin/ssh-keygen', '-lf', key], env=_ENV).decode().split()[1]
            key.unlink()
            with self.assertRaises(ValueError):
                enrollment.enroll_approver(owner, 'SHA256:'+'A'*43)
            enrollment.enroll_approver(owner, fingerprint)
            with self.assertRaises(ValueError):
                enrollment.enroll_approver(owner, fingerprint)
            self.assertEqual(setup.inventory(), ())
            with self.assertRaises(ValueError):
                with enrollment.signing_session():
                    self.fail('parallel signer')
            self.assertEqual(await self.separate(), (Finding.EMPTY_OBSERVED,)*2)
            self.assertIsNone(self.probe.confirmed)
        self.assertFalse((self.ctrl/'signer.sock').exists())
        self.assertFalse((self.ctrl/'signer.pub').exists())
        with enrollment.signing_session():
            self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.assertEqual(self.live.fetch.await_count, 2)

    async def test_agent_cleans_up_on_exception_without_replacing_existing_files(self):
        root = self.ctrl.parent/'exception'
        root.mkdir(0o700)
        with patch.object(identity, '_CONTROLLER', root/'ctrl'):
            setup.initialize()
            with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                with enrollment.signing_session():
                    raise RuntimeError('interrupted')
            self.assertEqual(sorted(path.name for path in identity._CONTROLLER.iterdir()),
                             ['generation', 'use.sqlite3'])
            (identity._CONTROLLER/'local.key').symlink_to(root/'absent')
            with self.assertRaises(ValueError):
                enrollment.provision_tls(False)
            self.assertFalse((root/'absent').exists())

    async def test_revocation_during_backup(self):
        async def backup(*args):
            receipt = await self.copy(*args)
            self.evidence.gates['approval_current'] = False
            return receipt
        self.backup.side_effect = backup
        self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.assertEqual(self.used(), 1)
        self.backup.assert_awaited_once()
        self.report.assert_not_awaited()

    async def test_independent_lock_required_before_signing(self):
        original = self.evidence.lock
        for override in (dict(scope='lab'), dict(actor='Other'), dict(state='uncertain'),
                         dict(state='idle', holder=None), dict(missing=['Other']), dict(latest=None)):
            public(self.gate.with_suffix('.json'), json.dumps(dict(original, **override)).encode())
            self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.gate.chmod(0o644)
        with self.assertRaises(ValueError):
            readback.lock_status()
        self.assertEqual(self.used(), 0)
        self.live.fetch.assert_not_awaited()

    async def test_handoff_during_backup_stops_before_report(self):
        async def handoff(*args):
            receipt = await self.copy(*args)
            new = dict(self.evidence.lock['holder'], claim='abcaefff-1234-4000-a000-aaaaaaaaaaaa')
            changed = dict(self.evidence.lock, holder=new, latest=new)
            public(self.gate.with_suffix('.json'), json.dumps(changed).encode())
            return receipt
        self.backup.side_effect = handoff
        self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.assertEqual(self.used(), 1)
        self.report.assert_not_awaited()

    async def test_withdrawn_owner_approval_stops_final_sample(self):
        async def withdraw(*args):
            result = await self.page_one(*args)
            (self.ctrl/'approval.sig').unlink()
            return result
        self.report.side_effect = withdraw
        self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.assertEqual(self.live.fetch.await_count, 1)
        self.assertEqual(self.used(), 1)

    async def test_separate_owner_and_approval_purpose(self):
        self.sign_approval(auth._NAMESPACE)
        self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.sign_approval()
        public(self.ctrl/'approver.pub', (self.ctrl/'signer.pub').read_bytes())
        # A valid owner-purpose signature by the observation agent must still fail.
        path = self.ctrl/'approval.json'
        tool('/usr/bin/ssh-keygen', '-Y', 'sign', '-f', self.ctrl/'signer.pub',
             '-n', readback._APPROVAL, path, agent=self.ctrl/'signer.sock')
        public(self.ctrl/'approval.sig', path.with_suffix('.json.sig').read_bytes())
        key, data, signature = readback._grant()
        auth._verify_signature(key, readback._APPROVAL, data, signature)
        self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.assertEqual(self.used(), 0)
        self.live.fetch.assert_not_awaited()

    async def test_no_reinitialization_or_silent_ledger_replacement(self):
        self.assertEqual(setup.inventory(), ())
        (self.ctrl/'peer.crt').unlink()
        self.assertEqual(setup.inventory(), ('peer.crt',))
        public(self.ctrl/'peer.crt', (self.bot/'local.crt').read_bytes())
        self.assertEqual(setup.inventory(), ())
        identity.installation()
        with self.assertRaises(ValueError):
            setup.initialize()
        public(self.ctrl.parent/'observer.initialised', b'd'*32)
        with self.assertRaises(ValueError):
            identity.installation()
        self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.live.fetch.assert_not_awaited()
        self.ctrl.rename(self.ctrl.parent/'archived')
        with self.assertRaises(FileExistsError):
            setup.initialize()
        self.assertFalse(self.ctrl.exists())

    async def test_gate_unavailable_or_malformed(self):
        for raw in (b'import sys; sys.exit(3)', b'print(1)', b'print(\'{"actor":1,"actor":1}\')'):
            public(self.gate, raw)
            self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.assertEqual(self.used(), 0)
        self.live.fetch.assert_not_awaited()

    async def test_mismatched_local_session(self):
        self.local = lambda: (self.admin, '1'*32, 'a'*40)
        self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.assertEqual(self.used(), 1)
        self.live.fetch.assert_not_awaited()

    async def test_missing_signer_socket(self):
        self.stop_agent()
        self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.assertEqual(self.used(), 0)
        self.live.fetch.assert_not_awaited()

    async def test_distinct_signer_cannot_use_other_key_in_agent(self):
        other = self.ctrl/'other'
        tool('/usr/bin/ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', other)
        other.unlink()
        public(self.ctrl/'signer.pub', b' '.join(other.with_suffix('.pub').read_bytes().split()[:2]))
        self.sign_approval()
        self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.assertEqual(self.used(), 0)
        self.live.fetch.assert_not_awaited()

    async def test_active_change_after_approval_cannot_be_resigned(self):
        self.evidence.runner['GITHUB_RUN_ATTEMPT'] = '3'
        self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.assertEqual(self.used(), 0)
        self.live.fetch.assert_not_awaited()

    async def test_config_must_be_private_and_not_redirected(self):
        signer = self.ctrl/'signer.pub'
        signer.chmod(0o664)
        self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        signer.chmod(0o600)
        signer.rename(self.ctrl/'other.pub')
        signer.symlink_to(self.ctrl/'other.pub')
        self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.assertEqual(self.used(), 0)
        self.live.fetch.assert_not_awaited()

    async def test_unrecognised_client_and_server_fail_before_admission(self):
        # Keep certificates valid and the server DNS name identical. Only the
        # dedicated peer pin differs from the credential being presented.
        rogue = self.bot.parent/'rogue'
        rogue.mkdir(0o700)
        certificate(rogue, identity._SERVER)
        for folder in (self.bot, self.ctrl):
            peer = folder/'peer.crt'
            saved = peer.read_bytes()
            public(peer, (rogue/'local.crt').read_bytes())
            self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
            public(peer, saved)
        self.assertEqual(self.used(), 0)
        self.live.fetch.assert_not_awaited()

    async def test_controller_disconnect_during_backup_burns_attempt(self):
        client, bot = socket.socketpair()
        control = asyncio.create_task(link.control(client, lambda: self.evidence))

        async def drop(*args):
            receipt = await self.copy(*args)
            control.cancel()
            await asyncio.gather(control, return_exceptions=True)
            return receipt

        self.backup.side_effect = drop
        try:
            self.assertIs(await asyncio.wait_for(self.receive(bot), 10), Finding.UNKNOWN)
        finally:
            control.cancel()
            await asyncio.gather(control, return_exceptions=True)
        self.assertEqual(self.used(), 1)
        self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.assertEqual(self.live.fetch.await_count, 1)
        self.report.assert_not_awaited()

    async def test_voice_change_after_report_stops_final_sample(self):
        async def change(*args):
            receipt = await self.page_one(*args)
            await self.live.event('VOICE_STATE_UPDATE', dict(guild_id=1, user_id=13, channel_id=102))
            return receipt
        self.report.side_effect = change
        self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.report.assert_awaited_once()
        self.assertEqual(self.live.fetch.await_count, 1)
        self.assertIsNone(self.probe.confirmed)

    async def test_new_pending_work_during_last_round_trip(self):
        original = link._send

        async def delayed(writer, *frame):
            if frame[0] == 'current' and frame[-1] == '8':
                self.db.execute("INSERT INTO squad_card_posts VALUES ('uncertain')")
                self.db.commit()
            await original(writer, *frame)

        with patch.object(link, '_send', delayed):
            self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.assertEqual(self.live.fetch.await_count, 2)

    async def test_revoked_certificate_during_report(self):
        async def revoked(*args):
            result = await self.page_one(*args)
            (self.bot/'peer.crt').unlink()
            return result
        self.report.side_effect = revoked
        self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.assertEqual(self.live.fetch.await_count, 1)

    async def test_wrong_challenge_stops_before_sampling(self):
        original = link._send

        async def wrong(writer, *frame):
            if frame[0] == 'observe':
                frame = ('observe', '0'*32, *frame[2:])
            await original(writer, *frame)

        with patch.object(link, '_send', wrong):
            self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.assertEqual(self.used(), 1)
        self.live.fetch.assert_not_awaited()

    async def split_delay(self, outbound, inbound):
        class Clock:
            time = staticmethod(time.time)
            elapsed = 0.

            @staticmethod
            def monotonic():
                return Clock.elapsed

        send = link._send

        async def delayed(writer, *frame):
            if frame[0] == 'final':
                Clock.elapsed += outbound
            if frame[0] == 'sampled' and frame[-1] == '8':
                Clock.elapsed += 2.5
            if frame[0] == 'empty_observed':
                Clock.elapsed += inbound
            await send(writer, *frame)

        with patch.object(link, 'time', Clock), patch.object(link, '_send', delayed):
            result, local = await self.exchange()
        self.assertIs(local, Finding.EMPTY_OBSERVED)
        self.assertEqual(self.live.fetch.await_count, 2)
        return result

    async def test_transport_segments_share_one_final_budget(self):
        self.assertIs(await self.split_delay(2., 1.), Finding.UNKNOWN)

    async def test_round_trip_deadline_is_exclusive(self):
        self.assertIs(await self.split_delay(2., .5), Finding.UNKNOWN)

    async def test_just_inside_round_trip_budget(self):
        self.assertIs(await self.split_delay(2., .499), Finding.EMPTY_OBSERVED)

    async def test_initial_exchange_includes_outbound_delay(self):
        class Clock:
            time = staticmethod(time.time)
            elapsed = 0.

            @staticmethod
            def monotonic():
                return Clock.elapsed

        send = link._send

        async def delayed(writer, *frame):
            if frame[0] == 'observe':
                Clock.elapsed += 2.
            if frame[0] == 'sampled' and frame[-1] == '2':
                Clock.elapsed += 3.
            await send(writer, *frame)

        with patch.object(link, 'time', Clock), patch.object(link, '_send', delayed):
            self.assertEqual(await self.exchange(), [Finding.UNKNOWN]*2)
        self.assertEqual(self.live.fetch.await_count, 1)
        self.backup.assert_not_awaited()
