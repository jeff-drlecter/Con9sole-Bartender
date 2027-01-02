"""No external server, credentials, deployment or production data."""
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
import hashlib
from pathlib import Path
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import unittest

from scripts import release_witness as witness, voice_fence as lock, release_control as wire
from test_voice_observation_link import certificate


def tls(root, server):
    other = root.parent / ('client' if server else 'server') / 'local.crt'
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.verify_mode = ssl.CERT_REQUIRED
    context.set_alpn_protocols([witness._PROTOCOL])
    context.load_cert_chain(root/'local.crt', root/'local.key')
    context.load_verify_locations(cafile=str(other))
    return context, hashlib.sha256(ssl.PEM_cert_to_DER_cert(other.read_text())).hexdigest()


def create(path, initial):
    path.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(path)) as db:
        db.execute(witness._SCHEMA)
        db.execute('INSERT INTO highwater VALUES(1, ?, ?, 0, ?)', (wire._raw(asdict(initial)), '', '' if not initial.epoch else '7'*64))
        db.commit()


_CHILD = """
import sys, select
sys.path.insert(0, 'tests')
from test_release_witness import tls, socket, Path, witness
root = Path(sys.argv[2])
ctx, pin = tls(root/'server', True)
def authorize(op, current, after, sent, recovered):
    if op == 'terminal' or after.phase == 'closed':
        return (bool(sent) and current.phase == 'uncertain'
                and sys.argv[4] == ('previous' if recovered else 'candidate'))
    return True
store = witness.Store(root/'mark.db', sys.argv[3], authorize, policy='7'*64)
with ctx.wrap_socket(socket.socket(fileno=int(sys.argv[1])), server_side=True) as sock:
    while select.select([sock], [], [], 12)[0]:
        try:
            witness.serve_one(sock, pin, store)
        except (OSError, ValueError):
            break
"""


@contextmanager
def separate_peer(root, initial, *, terminal='deny'):
    root.mkdir(mode=0o700)
    for name in ('client','server'):
        (root/name).mkdir(mode=0o700)
        certificate(root/name, name+'.invalid')
    create(root/'mark.db', initial)
    ctx, pin = tls(root/'client', False)
    local, other = socket.socketpair()
    with other, local, subprocess.Popen(
            [sys.executable, '-B', '-c', _CHILD, str(other.fileno()), str(root), initial.generation, terminal],
            stdin=subprocess.DEVNULL, pass_fds=(other.fileno(),), env={'LC_ALL':'C'}) as proc:
        other.close()
        local.settimeout(5)
        with ctx.wrap_socket(local, server_hostname='server.invalid') as sock:
            try:
                yield witness.Remote(sock, pin)
            finally:
                sock.close()
                proc.wait(timeout=5)


class WitnessTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.root/'mark.db'
        self.old = lock.Witness('a'*32, 0, 'closed', hashlib.sha256().hexdigest(), True)
        self.held = replace(self.old, phase='held', epoch=1, digest='1'*64)
        self.sealed = replace(self.held, phase='uncertain', digest='2'*64)
        create(self.path, self.old)
        self.allow = True
        self.store = witness.Store(self.path, self.old.generation, lambda *args: self.allow, policy='7'*64)

    def advance(self, old, new):
        return self.store.apply('advance', dict(old=asdict(old), new=asdict(new)))

    def test_stale_and_bad_phase_hold(self):
        self.assertTrue(self.advance(self.old, self.held))
        for old, new in [(self.old,self.held),(self.held,self.old),
                         (self.held,replace(self.sealed, generation='b'*32)),
                         (self.held,replace(self.sealed, epoch=2))]:
            with self.assertRaises(ValueError):
                self.advance(old,new)
        self.allow = False
        with self.assertRaises(ValueError):
            self.advance(self.held, self.sealed)
        self.assertEqual(self.store.apply('read', {}), asdict(self.held))

    def test_process_loss_reopen_and_replays(self):
        with separate_peer(self.root/'peer', self.old) as remote:
            self.assertTrue(remote.compare_and_swap(self.old, self.held))
            self.assertTrue(remote.compare_and_swap(self.held, self.sealed))
            remote.consume(self.sealed, '3'*64)
        store = witness.Store(self.root/'peer/mark.db', self.old.generation, lambda *args: True, policy='7'*64)
        self.assertEqual(store.apply('read', {}), asdict(self.sealed))
        args = dict(old=asdict(self.sealed), release='3'*64)
        for op, request in [('send', args), ('recover', dict(args, release='4'*64))]:
            with self.assertRaises(ValueError):
                store.apply(op, request)
        self.assertTrue(store.apply('recover', args))
        with self.assertRaises(ValueError):
            store.apply('recover', args)

    def test_reopened_claim_rejects_changed_authorization(self):
        self.advance(self.old, self.held)
        other = witness.Store(self.path, self.old.generation, lambda *args: True, policy='8'*64)
        with self.assertRaises(ValueError):
            other.apply('advance', dict(old=asdict(self.held), new=asdict(self.sealed)))
        self.assertEqual(self.store.apply('read', {}), asdict(self.held))
        self.advance(self.held, self.sealed)
        with self.assertRaises(ValueError):
            other.apply('send', dict(old=asdict(self.sealed), release='4'*64))
        self.assertTrue(self.store.apply('send', dict(old=asdict(self.sealed), release='4'*64)))

    def test_wrong_peer_pin_and_disconnect(self):
        with separate_peer(self.root/'peer', self.old) as remote:
            with self.assertRaises(ValueError):
                witness.Remote(remote.sock, 'd'*64)
            remote.sock.close()
            with self.assertRaises((ValueError,OSError,AttributeError)):
                remote.read()

    def test_ledger_restore_never_rewinds_highwater(self):
        from test_voice_fence import setup, inputs
        release = inputs('1'*64)
        fence = setup(self.root, release)
        prior = fence.path.read_bytes()
        with separate_peer(self.root/'peer', fence.authority.read()) as remote:
            fence.authority = remote
            fence.claim(release)
            fence.path.write_bytes(prior)
            with self.assertRaises(ValueError):
                fence.claim(release)
            self.assertEqual(remote.read().phase, 'held')

    def test_replaced_database_fails_closed(self):
        self.path.rename(self.root/'previous')
        create(self.path, self.old)
        with self.assertRaises(ValueError):
            self.store.apply('read', {})


@contextmanager
def signed_peer(root, initial, open_store):
    """A real private TLS stream. Use the enrolled policy and real durable store."""
    from concurrent.futures import ThreadPoolExecutor
    root.mkdir(mode=0o700)
    for name in ('client', 'server'):
        (root/name).mkdir(mode=0o700)
        certificate(root/name, name+'.invalid')
    path = root/'mark.db'
    create(path, initial)
    server, remote_pin = tls(root/'server', True)
    client, pin = tls(root/'client', False)
    local, remote = socket.socketpair()
    store = open_store(path)

    def serve():
        import select
        with server.wrap_socket(remote, server_side=True) as sock:
            while select.select([sock], [], [], 12)[0]:
                try:
                    witness.serve_one(sock, remote_pin, store)
                except (ValueError, OSError):
                    return

    with local, remote, ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(serve)
        local.settimeout(5)
        with client.wrap_socket(local, server_hostname='server.invalid') as sock:
            yield witness.Remote(sock, pin)
        future.result(timeout=5)
