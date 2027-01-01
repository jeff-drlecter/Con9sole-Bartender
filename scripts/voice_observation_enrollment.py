"""Explicit, offline enrollment. No Bot hook, grant signing, network or release action."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import ssl
import stat
import subprocess
import sys
import tempfile
import time

from core.voice_probe_ipc import PAIR_WINDOW
from scripts import voice_observation_identity as identity
from scripts.voice_observation_authority import _private, _require, _text
from scripts.voice_observation_setup import _create, inventory

_ENV = {'LC_ALL': 'C', 'PATH': '/usr/bin:/bin', 'SSH_ASKPASS_REQUIRE': 'never'}
_OPENSSL = '/usr/bin/openssl'
_VERIFY = '/opt/homebrew/opt/openssl@3/bin/openssl' if sys.platform == 'darwin' else _OPENSSL
_CLIENT = 'controller.con9sole.invalid'


def _run(*cmd, data=b'', agent=None):
    env = dict(_ENV, SSH_AUTH_SOCK=str(agent)) if agent else _ENV
    return subprocess.run(cmd, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          start_new_session=True, check=True, timeout=5, env=env,
                          umask=0o077).stdout


def _unused(*paths):
    _require(not any(os.path.lexists(path) for path in paths))


def _fingerprint(pem):
    _require(re.fullmatch(r'-----BEGIN CERTIFICATE-----\n[A-Za-z0-9+/=\n]+-----END CERTIFICATE-----',
                          pem))
    der = ssl.PEM_cert_to_DER_cert(pem)
    _require(ssl.DER_cert_to_PEM_cert(der).strip() == pem)
    return identity._pin(der)


def _cert(path, server, *, workload=False):
    fingerprint = _fingerprint(identity._public(path))
    host = 'workload.con9sole.invalid' if workload else (identity._SERVER if server else _CLIENT)
    role = 'Server' if server else 'Client'
    extensions = _run(_VERIFY, 'x509', '-in', path, '-noout', '-ext',
                      'basicConstraints,keyUsage,extendedKeyUsage,subjectAltName')
    values = [line.strip() for line in extensions.decode('ascii').splitlines() if line.startswith(' ')]
    _require(sorted(values) == sorted(['CA:FALSE', 'Digital Signature',
                                       f'TLS Web {role} Authentication', f'DNS:{host}']))
    # Mac's bundled LibreSSL cannot anchor these pinned non-CA leaves.
    _run(_VERIFY, 'verify', '-trusted', path, '-check_ss_sig',
         '-verify_hostname', host, '-purpose',
         'sslserver' if server else 'sslclient', path)
    _run(_OPENSSL, 'x509', '-in', path, '-noout', '-checkend', str(PAIR_WINDOW))
    return fingerprint


def provision_tls(server, *, workload=False):
    """Generate only this endpoint's credential on its protected local mount."""
    _require(type(workload) is bool and (not workload or server is False))
    root = identity._folder(server)
    stem = 'workload' if workload else 'local'
    key, leaf = root/(stem+'.key'), root/(stem+'.crt')
    _unused(key, leaf)
    name = 'workload.con9sole.invalid' if workload else (identity._SERVER if server else _CLIENT)
    purpose = 'serverAuth' if server or workload else 'clientAuth'
    with tempfile.TemporaryDirectory(dir=root) as temp:
        folder = Path(temp)
        conf = folder/'req.cnf'
        _create(conf, (f'[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=ext\n'
                       f'[dn]\nCN={name}\n[ext]\nbasicConstraints=critical,CA:FALSE\n'
                       f'keyUsage=critical,digitalSignature\nextendedKeyUsage={purpose}\n'
                       f'subjectAltName=DNS:{name}\n').encode('ascii'))
        private, public = folder/'key', folder/'cert'
        _run(_OPENSSL, 'ecparam', '-name', 'prime256v1', '-genkey', '-noout', '-out', private)
        _run(_OPENSSL, 'req', '-new', '-x509', '-days', '90', '-sha256', '-config', conf,
             '-key', private, '-out', public)
        _private(private, stat.S_ISREG)
        fingerprint = _cert(public, server or workload, workload=workload)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
        ctx.load_cert_chain(public, private, password=lambda: b'')
        # Same filesystem, exclusive publication. Partial state cannot be silently replaced.
        os.link(private, key)
        private.unlink()
        os.link(public, leaf)
        public.unlink()
    return fingerprint


def enroll_peer(server, pem, expected_sha256):
    """Public leaf and a separately authenticated DER fingerprint, never a private key."""
    root = identity._folder(server)
    peer = root/'peer.crt'
    _unused(peer)
    _require(type(pem) is bytes and 0 < len(pem) <= 8192)
    _text('[0-9a-f]{64}', expected_sha256)
    _require(_fingerprint(pem.decode('ascii').strip()) == expected_sha256)
    with tempfile.TemporaryDirectory(dir=root) as temp:
        incoming = Path(temp)/'peer'
        _create(incoming, pem)
        _require(_cert(incoming, not server) == expected_sha256 != _cert(root/'local.crt', server))
        _create(peer, pem)


def enroll_approver(public_key, expected_fingerprint):
    """The controller has no owner key generation or approval signing operation."""
    root = identity._folder(False)
    target = root/'approver.pub'
    _unused(target)
    _text(r'ssh-ed25519 [A-Za-z0-9+/]{68}', public_key)
    _text(r'SHA256:[A-Za-z0-9+/]{43}', expected_fingerprint)
    public = (public_key + '\n').encode('ascii')
    info = _run('/usr/bin/ssh-keygen', '-E', 'sha256', '-lf', '-', data=public).decode().split()
    _require(info[:2] == ['256', expected_fingerprint] and info[-1] == '(ED25519)')
    if os.path.lexists(root/'signer.pub'):
        _require(identity._public(root/'signer.pub') != public_key)
    _create(target, public)


@contextmanager
def signing_session():
    """One fresh, short-lived agent per approval window. No inherited or persistent identities."""
    root = identity._folder(False)
    inventory()
    sock, signer = root/'signer.sock', root/'signer.pub'
    _unused(sock, signer)
    process = subprocess.Popen(['/usr/bin/ssh-agent', '-D', '-P', '', '-a', sock, '-t', str(PAIR_WINDOW)],
                               env=_ENV, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, umask=0o077)
    published = None
    try:
        deadline = time.monotonic() + 3
        while not sock.is_socket():
            _require(process.poll() is None and time.monotonic() < deadline)
            time.sleep(.01)
        socket_id = _private(sock, stat.S_ISSOCK)
        with tempfile.TemporaryDirectory(dir=root) as temp:
            key = Path(temp)/'temporary'
            _run('/usr/bin/ssh-keygen', '-q', '-t', 'ed25519', '-C', '', '-N', '', '-f', key)
            _private(key, stat.S_ISREG)
            public = _text(r'ssh-ed25519 [A-Za-z0-9+/]{68}', identity._public(key.with_suffix('.pub')))
            _require(process.poll() is None and socket_id == _private(sock, stat.S_ISSOCK))
            _run('/usr/bin/ssh-add', '-q', '-t', str(PAIR_WINDOW), key, agent=sock)
            key.unlink()
        _require(process.poll() is None and socket_id == _private(sock, stat.S_ISSOCK))
        keys = _run('/usr/bin/ssh-add', '-L', agent=sock).decode().splitlines()
        _require(len(keys) == 1 and ' '.join(keys[0].split()[:2]) == public)
        if os.path.lexists(root/'approver.pub'):
            _require(identity._public(root/'approver.pub') != public)
        _create(signer, (public + '\n').encode('ascii'))
        published = _private(signer, stat.S_ISREG)
        yield
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if published is not None and _private(signer, stat.S_ISREG) == published:
            signer.unlink()
