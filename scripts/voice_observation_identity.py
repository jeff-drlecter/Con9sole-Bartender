"""Private installation and agent-backed issuer. No command or deployment entry point."""
from dataclasses import dataclass, replace
import hashlib
import os
from pathlib import Path
import pwd
import ssl
import stat
import sys
import subprocess
import tempfile
import time

from scripts.voice_observation_authority import (
    Admission, Installation, Permit, _ID, _NAMESPACE, _payload, _private, _require, _text,
)
from core.voice_probe_ipc import PAIR_WINDOW

# Provision separately, outside the checkout and the production data volume.
_CONTROLLER = (Path('/var/lib/con9sole-observer/controller') if sys.platform == 'linux' else
               Path(pwd.getpwuid(os.geteuid()).pw_dir) / 'Library/Application Support/Con9soleRelease/observer')
_BOT = Path('/run/con9sole-observer')
_PROTOCOL = 'con9sole-observe-1'
_SERVER = 'bot.con9sole.invalid'


def _folder(server):
    root = _BOT if server else _CONTROLLER
    _require(root.is_absolute() and root.resolve(strict=True) == root)
    _private(root, stat.S_ISDIR)
    return root


def _public(path):
    _private(path, stat.S_ISREG)
    _require(0 < path.stat().st_size <= 8192)
    return path.read_text(encoding='ascii').strip()


def _pin(cert):
    return hashlib.sha256(cert).hexdigest()


def pins(server):
    root = _folder(server)
    own = _pin(ssl.PEM_cert_to_DER_cert(_public(root/'local.crt')))
    peer = _pin(ssl.PEM_cert_to_DER_cert(_public(root/'peer.crt')))
    _require(own != peer)
    client, bot = (peer, own) if server else (own, peer)
    channel = _pin(f'{_PROTOCOL} {client} {bot}'.encode('ascii'))
    return channel, peer


def transport(server):
    """Fresh TLS context per stream. Neither system roots nor caller-supplied trust."""
    root = _folder(server)
    channel, peer = pins(server)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.set_alpn_protocols([_PROTOCOL])
    ctx.options |= ssl.OP_NO_TICKET
    if server:
        ctx.num_tickets = 0
    ctx.load_verify_locations(cadata=_public(root/'peer.crt'))
    _private(root/'local.key', stat.S_ISREG)
    # Only the TLS library opens this protected mount. No interactive prompt.
    ctx.load_cert_chain(root/'local.crt', root/'local.key', password=lambda: b'')
    _require((channel, peer) == pins(server))
    return ctx, channel, peer


def authenticate(tls, channel, peer, server):
    _require(tls.version() == 'TLSv1.3' and tls.selected_alpn_protocol() == _PROTOCOL
             and not tls.session_reused and _pin(tls.getpeercert(binary_form=True)) == peer
             and (channel, peer) == pins(server))


def installation():
    root = _folder(False)
    key = _text(r'ssh-ed25519 [A-Za-z0-9+/]{68}', _public(root/'signer.pub'))
    generation = _text(_ID, _public(root/'generation'))
    _private(root.parent, stat.S_ISDIR)
    _require(generation == _public(root.parent/'observer.initialised'))
    return Installation(key, root/'use.sqlite3', generation, pins(False)[0])


@dataclass(frozen=True)
class Approval:
    """From a protected, independent operator readback. Never from the wire."""
    approval: str
    issued: int
    expires: int
    approved_digest: str  # fixed by the protected issuer before the request


def admit(readback, channel):
    """Only the release controller runs this, on a worker thread after mutual TLS."""
    root = installation()
    _require(root.channel == channel)
    approved, evidence = readback()
    _require(type(approved) is Approval and type(approved.issued) is int and type(approved.expires) is int
             and approved.issued <= time.time() < approved.expires <= approved.issued + PAIR_WINDOW)
    permit = Permit(approved.approval, approved.issued, approved.expires, b'')
    payload = _payload(root, permit, evidence)
    _require(approved.approved_digest == _pin(payload))
    signature = _sign(root, payload, _NAMESPACE)

    def live():
        current, evidence = readback()
        _require(type(current) is Approval and current == approved)
        return evidence

    admission = Admission(replace(permit, signature=signature), live, installation_readback=installation)
    fields = admission.begin()
    return admission, fields


def _sign(root, payload, namespace):
    agent = _folder(False)/'signer.sock'
    _private(agent, stat.S_ISSOCK)
    # Standalone public file. Never consult an inherited agent, user key paths
    # or arbitrary content to sign. The signature has no cutover authority.
    with tempfile.TemporaryDirectory() as tmp:
        public = Path(tmp)/'identity.pub'
        public.write_text(root.public_key + '\n', encoding='ascii')
        proof = subprocess.run(['/usr/bin/ssh-keygen', '-Y', 'sign', '-f', str(public), '-n', namespace],
                               input=payload, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               start_new_session=True, check=True, timeout=2,
                               env={'SSH_AUTH_SOCK': str(agent), 'SSH_ASKPASS_REQUIRE': 'never', 'LC_ALL': 'C'})

    return proof.stdout
