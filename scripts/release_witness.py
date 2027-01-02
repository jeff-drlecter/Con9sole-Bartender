"""Independent witness for the sole release ledger. No listener or bootstrap.

Both peers receive a dedicated connected mutually authenticated TLS channel
from their respective protected supervisors. Neither endpoint reads job input.
The witness DB lives outside the controller's failure and restore domain.
"""
from contextlib import closing
from dataclasses import asdict
import errno
import hashlib
import secrets
import sqlite3
import ssl
import stat
from threading import Lock
import time

from scripts import release_control as wire, voice_fence as lock
from scripts import voice_observation_identity as identity
from scripts.voice_observation_authority import _ID, _private, _require, _text

_DIGEST = '[0-9a-f]{64}'

_PROTOCOL = 'con9sole-witness/1'
_SCHEMA = ('CREATE TABLE highwater (single INTEGER PRIMARY KEY CHECK(single=1), '
           'record BLOB NOT NULL, sent TEXT NOT NULL, recovered INTEGER NOT NULL, policy TEXT NOT NULL)')
_SECONDS = 1.0


def _valid(value):
    _require(type(value) is lock.Witness and value.sole_authority is True
             and type(value.epoch) is int and 0 <= value.epoch < 2**63
             and value.phase in ('closed', 'held', 'uncertain'))
    _text(_ID, value.generation)
    _text('[0-9a-f]{64}', value.digest)
    _require(value.epoch or value.phase == 'closed')
    return value


def _transition(old, new):
    _require(new.generation == old.generation and new.digest != old.digest)
    if old.phase == 'closed':
        _require(new.phase == 'held' and new.epoch == old.epoch + 1)
    else:
        _require(new.epoch == old.epoch and (new.phase == 'closed'
                 or (old.phase == 'held' and new.phase == 'uncertain')))


class Store:
    """Pinned, pre-enrolled witness. Never initialize from the incoming ledger."""

    def __init__(self, path, generation, authorize, *, policy, client_pin=None):
        self.client_pin = client_pin if client_pin is None else _text(_DIGEST, client_pin)
        self.path = path
        self.generation = _text(_ID, generation)
        self.policy = _text(_DIGEST, policy)
        self.authorize = authorize
        self.identity = self._check()

    def _check(self):
        _require(self.path.is_absolute() and self.path.resolve(strict=True) == self.path)
        _private(self.path.parent, stat.S_ISDIR)
        return _private(self.path, stat.S_ISREG)

    def apply(self, op, args):
        _require(self._check() == self.identity)
        with closing(sqlite3.connect(self.path.as_uri()+'?mode=rw', uri=True,
                                     timeout=.1, isolation_level=None)) as db:
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('PRAGMA fullfsync=ON')
            db.execute('PRAGMA synchronous=EXTRA')
            db.execute('BEGIN IMMEDIATE')
            _require(db.execute('PRAGMA journal_mode').fetchone() == ('delete',)
                     and db.execute('SELECT sql FROM sqlite_master').fetchall() == [(_SCHEMA,)])
            (single, body, sent, recovered, policy), = db.execute('SELECT * FROM highwater')
            current = _valid(lock.Witness(**wire._parse(body)))
            _require(single == 1 and current.generation == self.generation
                     and recovered in (0, 1) and (not recovered or sent)
                     and type(sent) is str and (not sent or _text(_DIGEST, sent)))
            # A new process must prove the same approval and image pair before
            # continuing an unfinished epoch. Never adopt a different signed plan.
            if current.phase == 'closed':
                _require((not current.epoch and policy == '' and not sent)
                         or (current.epoch and _text(_DIGEST, policy)))
            else:
                _require(policy == self.policy)
            if op == 'read':
                _require(args == {})
                return asdict(current)
            _require(args['old'] == asdict(current) and _valid(lock.Witness(**args['old'])) == current)
            after = current
            if op == 'advance':
                _require(set(args) == {'old', 'new'})
                after = _valid(lock.Witness(**args['new']))
                _transition(current, after)
                if after.phase == 'held':
                    sent, recovered, policy = '', 0, self.policy
            elif op in ('send', 'recover'):
                _require(current.phase == 'uncertain' and set(args) == {'old', 'release'})
                binding = _text(_DIGEST, args['release'])
                if op == 'send':
                    _require(not sent and not recovered)
                    sent = binding
                else:
                    _require(sent == binding and not recovered)
                    recovered = 1
            elif op == 'readback':
                # No state transition and no way to learn a missing receipt.
                _require(current.phase == 'uncertain' and set(args) == {'old','release','recovery'}
                         and type(args['recovery']) is bool and args['recovery'] is bool(recovered)
                         and sent == _text(_DIGEST, args['release']))
            elif op == 'terminal':
                _require(set(args) == {'old'} and current.phase != 'closed')
            else:
                raise ValueError('Invalid witness operation')
            # Local, independently verified grant/terminal evidence. A peer
            # assertion, even over TLS, cannot authorize a write or closure.
            _require(self.authorize(op, current, after, sent, recovered) is True)
            _require(self.identity == self._check())
            if op not in ('terminal', 'readback'):
                update = db.execute('UPDATE highwater SET record=?, sent=?, recovered=?, policy=? '
                                    'WHERE single=1 AND record=?',
                                    (wire._raw(asdict(after)), sent, recovered, policy, body))
                _require(update.rowcount == 1)
            db.commit()
            _require(self.identity == self._check())
            return True


def _peer(sock, pin, server):
    _require(isinstance(sock, ssl.SSLSocket) and sock.server_side is server
             and sock.context.verify_mode == ssl.CERT_REQUIRED and sock.version() == 'TLSv1.3'
             and sock.selected_alpn_protocol() == _PROTOCOL and not sock.session_reused
             and hashlib.sha256(sock.getpeercert(binary_form=True)).hexdigest() == _text(_DIGEST, pin))


def _receive(sock, deadline):
    def exact(n):
        buf = bytearray()
        while len(buf) < n:
            sock.settimeout(deadline - time.monotonic())
            piece = sock.recv(n-len(buf))
            if not piece:
                raise ConnectionAbortedError('witness stream ended')
            buf.extend(piece)
        return bytes(buf)
    size = int.from_bytes(exact(2), 'big')
    _require(0 < size <= 2048)
    return wire._parse(exact(size))


def _send(sock, obj, deadline):
    body = wire._raw(obj)
    _require(0 < len(body) <= 2048)
    sock.settimeout(deadline - time.monotonic())
    sock.sendall(len(body).to_bytes(2, 'big') + body)


def serve_one(sock, pin, store):
    """One request on a dedicated link. Close the link on any error."""
    _require(store.client_pin is None or pin == store.client_pin)
    _peer(sock, pin, True)
    deadline = time.monotonic() + _SECONDS
    req = _receive(sock, deadline)
    _require(set(req) == {'nonce','op','args'})
    nonce = _text(_ID, req['nonce'])
    result = store.apply(req['op'], req['args'])
    _send(sock, dict(nonce=nonce, result=result), deadline)


class Remote:
    def __init__(self, sock, pin, *, reconnect=None):
        _peer(sock, pin, False)
        self.sock, self.pin, self.busy = sock, pin, Lock()
        self._reconnect, self._pending, self._failed = reconnect, None, False

    def _call(self, op, *, _switch=False, **args):
        _require(self.busy.acquire(blocking=False))
        try:
            _require(not self._failed)
            if op in ('send', 'recover'):
                _require(self._pending is None)
            if _switch:
                # Only the same live supervisor, after the corresponding
                # consume ACK and a confirmed replacement. Never retry an RPC.
                _require(op == 'readback' and self._pending == args)
                self._pending = None
                _require(callable(self._reconnect))
                old = self.sock
                old.close()
                self.sock = self._reconnect()
                _require(self.sock is not old)
            _peer(self.sock, self.pin, False)
            nonce = secrets.token_hex(16)
            deadline = time.monotonic() + _SECONDS
            _send(self.sock, dict(op=op, nonce=nonce, args=args), deadline)
            response = _receive(self.sock, deadline)
            _require(set(response) == {'nonce','result'} and response['nonce'] == nonce
                     and time.monotonic() < deadline)
            if op in ('send', 'recover'):
                _require(response['result'] is True)
                self._pending = dict(args, recovery=op == 'recover')
            if _switch:
                _require(response['result'] is True)
            return response['result']
        except BaseException:
            self._failed = True
            self.sock.close()
            raise
        finally:
            self.busy.release()

    def require_channel(self, plan):
        _require(not self._failed and callable(self._reconnect)
                 and self.pin == plan['witness'] and self._pending is None)
        _peer(self.sock, self.pin, False)

    def read(self):
        return _valid(lock.Witness(**self._call('read')))

    def compare_and_swap(self, old, new):
        return self._call('advance', old=asdict(old), new=asdict(new)) is True

    def reconciled(self, before):
        return self._call('terminal', old=asdict(before)) is True

    def consume(self, before, binding, *, recovery=False):
        _require(self._call('recover' if recovery else 'send',
                            old=asdict(before), release=binding) is True)

    def after_update(self, before, binding, *, recovery=False):
        self._call('readback', _switch=True, old=asdict(before), release=binding, recovery=recovery)


def _channel_root(server):
    return identity._folder(False) / 'witness'


def _connect(raw, plan, server):
    """One fresh TLS session on a supervisor-provided private stream, no listener."""
    root = _channel_root(server)
    _require(root.resolve(strict=True) == root)
    _private(root, stat.S_ISDIR)
    own, peer = ('witness', 'supervisor') if server else ('supervisor', 'witness')
    _require(plan[own] != plan[peer])

    def certificate(filename, role):
        pem = identity._public(root/filename)
        _require(hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest() == plan[role])
        return pem

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.options |= ssl.OP_NO_TICKET
    if server:
        ctx.num_tickets = 0
    ctx.set_alpn_protocols([_PROTOCOL])
    ctx.load_verify_locations(cadata=certificate('peer.crt', peer))
    certificate('local.crt', own)
    _private(root/'local.key', stat.S_ISREG)
    ctx.load_cert_chain(root/'local.crt', root/'local.key', password=lambda: b'')
    raw.settimeout(_SECONDS)
    try:
        sock = ctx.wrap_socket(raw, server_side=server,
                               server_hostname=None if server else 'witness.con9sole.invalid')
    except OSError as exc:
        # macOS getpeername() on an already closed peer can return EINVAL
        # before the TLS handshake even starts. Scope only this socket error.
        if exc.errno in (errno.EINVAL, errno.ENOTCONN):
            raise ConnectionAbortedError('witness disconnected during handshake') from exc
        raise
    try:
        _peer(sock, plan[peer], server)
        return sock
    except BaseException:
        sock.close()
        raise


def connect_controller(dial, plan):
    """Use only an independently provisioned dialer and the verified v2 plan."""
    pins = dict(plan)

    def connect():
        with dial() as raw:
            return _connect(raw, pins, False)
    return Remote(connect(), pins['witness'], reconnect=connect)


def serve_channel(raw, store, plan):
    """Serve a pre-enrolled witness on one authenticated stream until closed."""
    _require(plan['supervisor'] == store.client_pin)
    import select
    # This function owns one channel, never the supervisor. Closing a
    # connection carries no acknowledgement or authorization to retry.
    try:
        with _connect(raw, plan, True) as sock:
            while sock.pending() or select.select([sock], [], [], 300)[0]:
                serve_one(sock, plan['supervisor'], store)
    except (ConnectionError, ssl.SSLError, TimeoutError):
        # The durable store may already have committed before a failed write.
        # Do not change it, reply again, or infer a terminal release result.
        return None
