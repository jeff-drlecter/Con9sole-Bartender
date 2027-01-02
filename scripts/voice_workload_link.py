"""One GitHub job over a pre-connected private transport. No listener or dispatch."""
import asyncio
import hashlib
import ipaddress
import json
import secrets
import ssl
import stat
import time

from scripts import voice_observation_identity as identity
from scripts import voice_machine_observation as machine
from scripts import voice_workload as workload
from scripts.voice_cutover import REPLY_WINDOW
from scripts.voice_observation import Finding
from scripts.voice_observation_authority import _require
from scripts.voice_workload import audience

_ALPN = 'con9sole-workload-1'


def private_address(address):
    ip = ipaddress.IPv4Address(address)
    _require(str(ip) == address and any(ip in ipaddress.ip_network(net)
             for net in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')))


def registration(address):
    """Return public enrollment material only. Never write files or configure GitHub."""
    private_address(address)
    return _profile(address=address)


def direct_registration(machine_id):
    from scripts.voice_observation_authority import _text
    return _profile(machine=_text('[a-f0-9]{1,32}', machine_id))


def _profile(**route):
    from scripts.voice_observation_enrollment import _cert
    leaf = identity._folder(False)/'workload.crt'
    pin = _cert(leaf, True, workload=True)
    certificate = identity._public(leaf)
    _require(identity._pin(ssl.PEM_cert_to_DER_cert(certificate)) == pin)
    text = json.dumps(dict(**route, certificate=certificate), separators=(',', ':'))
    return text, hashlib.sha256(text.encode('ascii')).hexdigest()


def enrolled_workflow(template, approved_digest):
    """Prepare a reviewable immutable version, never grant the caller a dynamic trust pin."""
    from scripts.voice_observation_authority import _text
    anchor = 'const profileDigest = null;'
    _require(template.count(anchor) == 1)
    digest = _text('[a-f0-9]{64}', approved_digest)
    return template.replace(anchor, f"const profileDigest = '{digest}';")


def _accept(sock):
    # A separate, dedicated server identity, never either Bot/observer key.
    root = identity._folder(False)
    leaf, key = root/'workload.crt', root/'workload.key'
    identity._private(key, stat.S_ISREG)
    pin = identity._pin(ssl.PEM_cert_to_DER_cert(identity._public(leaf)))
    for other in ('local.crt', 'peer.crt'):
        _require(pin != identity._pin(ssl.PEM_cert_to_DER_cert(identity._public(root/other))))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    ctx.options |= ssl.OP_NO_TICKET
    ctx.num_tickets = 0
    ctx.set_alpn_protocols([_ALPN])
    ctx.load_cert_chain(leaf, key, password=lambda: b'')
    sock.settimeout(REPLY_WINDOW)
    conn = ctx.wrap_socket(sock, server_side=True)
    try:
        _require(conn.selected_alpn_protocol() == _ALPN and not conn.session_reused)
        return conn, pin
    except BaseException:
        conn.close()
        raise


def _read(conn, size, deadline):
    data = bytearray()
    while len(data) < size:
        left = deadline - time.monotonic()
        _require(left > 0)
        conn.settimeout(left)
        chunk = conn.recv(size - len(data))
        _require(chunk)
        data.extend(chunk)
    return bytes(data)


class _Exchange:
    def __init__(self, conn, pin):
        self.conn, self.pin = conn, pin
        self.used = False
        self.fields = None

    def current(self):
        root = identity._folder(False)
        _require(self.conn.selected_alpn_protocol() == _ALPN
                 and identity._pin(ssl.PEM_cert_to_DER_cert(identity._public(root/'workload.crt'))) == self.pin)

    def live(self):
        # A local TLS state check or buffered send cannot establish that the
        # job still has the connection after a long backup. Require a fresh
        # echo on that stream, within the existing final observation budget.
        _require(self.used)
        self.current()
        deadline = time.monotonic() + REPLY_WINDOW
        nonce = secrets.token_bytes(32)
        self.conn.settimeout(REPLY_WINDOW)
        self.conn.sendall(nonce)
        _require(_read(self.conn, len(nonce), deadline) == nonce and time.monotonic() < deadline)
        self.current()

    def request(self, scope):
        # Only send the domain-separated digest. No raw ledger data or Bot identity.
        _require(not self.used)
        self.used = True
        self.current()
        deadline = time.monotonic() + REPLY_WINDOW
        self.fields = json.loads(scope)
        workload.current_run(self.fields)
        self.current()
        self.conn.settimeout(deadline - time.monotonic())
        self.conn.sendall(bytes.fromhex(audience(scope).rsplit(':', 1)[1]))
        length = int.from_bytes(_read(self.conn, 2, deadline), 'big')
        _require(0 < length <= 16384)
        assertion = _read(self.conn, length, deadline)
        self.current()
        _require(time.monotonic() < deadline)
        return assertion


async def observe_job(sock, inventory, connect, operations, coverage, *, before_ack=None, archive=None, observed=None):
    """Run the observer once. The host supplies current protected readbacks.

    A connected job never owns the lock or chooses the target. The terminal
    acknowledgement reports a completed observation only, not permission.
    """
    try:
        with sock:
            async with asyncio.timeout(REPLY_WINDOW):
                expected = await asyncio.to_thread(inventory)
                status = await asyncio.to_thread(machine.preflight, expected)
                if status is not machine.Readiness.COMPATIBLE:
                    return status, Finding.UNKNOWN
                conn, pin = await asyncio.to_thread(_accept, sock)
            with conn:
                job = _Exchange(conn, pin)

                def runtime():
                    current = inventory()
                    _require(current == expected)
                    return current

                def readback():
                    result = operations()
                    job.current()
                    return result

                previous = None
                def checked_coverage(scope, challenge):
                    nonlocal previous
                    if previous is not None:
                        _require(previous is challenge)
                        workload.current_run(job.fields)
                        job.live()
                    previous = challenge
                    return coverage(scope, challenge)

                options = {} if archive is None else {'archive': archive}
                if observed is not None:
                    options["observed"] = observed
                status, finding = await machine.observe(runtime, connect, readback, job.request, checked_coverage,
                                                        **options)
                if finding is Finding.EMPTY_OBSERVED:
                    _require(job.used)
                    async with asyncio.timeout(REPLY_WINDOW):
                        await asyncio.to_thread(job.current)
                        if before_ack is not None:
                            await asyncio.to_thread(before_ack)
                        await asyncio.to_thread(conn.sendall, b'observation-only\n')
                return status, finding
    except Exception:
        return machine.Readiness.HOLD, Finding.UNKNOWN
