"""Narrow release readback. Never create a claim, sign an approval or run a deploy.

The two trust anchors are installed independently of the checkout. The policy
issuer authorizes one exact range. Only the controller holding the migrated
fence can attest that it is still current, or durably seal that same claim.
"""
from base64 import b64decode, b64encode
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import secrets
import stat
import sys
import time
import urllib.request

from core.voice_probe_ipc import PAIR_WINDOW
from scripts import voice_fence as lock, voice_release_authority as history, voice_workload as github
from scripts.voice_observation_authority import (
    Evidence, REPO, _ID, _SHA, _WORKFLOW, _require, _text, _verify_signature,
)
from scripts.voice_observation_readback import _unique

_POLICY = 'con9sole.release.range.v1'
_LIVE = 'con9sole.release.lock.v1'
_STAGES = ('inspect', 'check', 'route', 'backup', 'seal')
_COMMAND = ['/usr/local/libexec/con9sole-release-readback']
_WINDOW = 5
_LIMIT = 32768
_KEY = r'ssh-ed25519 [A-Za-z0-9+/]{68}'
# macOS exposes /etc via a system symlink. Pin the physical path at
# import without following a configurable link or accepting a second root.
_INSTALL = (Path('/private/etc') if sys.platform == 'darwin' else Path('/etc')) / 'con9sole-release/authority.json'


def _raw(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')


def _parse(raw):
    _require(0 < len(raw) <= _LIMIT)
    obj = json.loads(raw, object_pairs_hook=_unique)
    _require(type(obj) is dict and _raw(obj) == raw)
    return obj


@dataclass(frozen=True)
class Trust:
    machine: str
    generation: str
    issuer: str
    controller: str

    def validate(self):
        _text('[0-9a-f]{1,32}', self.machine)
        _text(_ID, self.generation)
        _text(_KEY, self.issuer)
        _text(_KEY, self.controller)
        _require(self.issuer != self.controller)
        _require(b64decode(self.issuer.split()[1], validate=True) !=
                 b64decode(self.controller.split()[1], validate=True))


def _context(env, stage):
    _require(stage in _STAGES and env['GITHUB_REPOSITORY'] == REPO
             and env['GITHUB_REPOSITORY_ID'] == github._ID
             and env['GITHUB_REPOSITORY_OWNER_ID'] == github._OWNER
             and env['GITHUB_EVENT_NAME'] == 'push' and env['GITHUB_REF'] == 'refs/heads/main'
             and env['GITHUB_REF_PROTECTED'] == 'true' and env['GITHUB_RUN_ATTEMPT'] == '1'
             and env['GITHUB_WORKFLOW_REF'] == _WORKFLOW and not env.get('CANDIDATE')
             and env['GITHUB_WORKFLOW_SHA'] == env['GITHUB_SHA'])
    return dict(stage=stage, target=_text(_SHA, env['GITHUB_SHA']),
                run=_text('[1-9][0-9]{0,18}', env['GITHUB_RUN_ID']) + '.1')


def _validate(trust, context, packet):
    trust.validate()
    _require(set(packet) == {'mandate', 'signature'})
    obj = packet['mandate']
    _verify_signature(trust.issuer, _POLICY, _raw(obj), b64decode(packet['signature'], validate=True))
    _require(set(obj) == {'grant','evidence','commits','route','ci_attempt'})
    release = Evidence(**obj['evidence'])
    _require(set(release.runner) == {
        'GITHUB_REPOSITORY', 'GITHUB_REF', 'GITHUB_REF_PROTECTED', 'GITHUB_WORKFLOW_REF',
        'GITHUB_EVENT_NAME', 'GITHUB_SHA', 'GITHUB_WORKFLOW_SHA', 'GITHUB_RUN_ID',
        'GITHUB_RUN_ATTEMPT', 'MACHINE', 'IMAGE', 'REQUEST'})
    grant = lock.Grant(**obj['grant'])
    fields = lock.intent(release)
    _require(type(grant.epoch) is int and grant.epoch > 0 and grant.generation == trust.generation
             and _text(_ID, grant.approval) and grant.scope == lock.scope(release)
             and type(grant.issued) is int and type(grant.expires) is int
             and grant.issued <= time.time() < grant.expires <= grant.issued + PAIR_WINDOW)
    _require(fields['attempt'] == context['run'] and fields['target'] == context['target']
             and fields['machine'] == trust.machine and type(obj['commits']) is list
             and obj['route'] in ('image','feature') and type(obj['ci_attempt']) is int
             and obj['ci_attempt'] > 0)
    _require(all(release.gates[key] is True for key in (
        'approval_current','admin_premerge','admin_prerelease','run_current','range_authorized')))
    _text(_ID, release.admin_session)
    history._approved_range(fields['target'], fields['running'], fields['active'], tuple(obj['commits']))
    return release, grant


def respond(request, trust, current, fence, attest, *, authorized_context):
    """Trusted controller only, after caller authentication by the fixed command.

    current() independently reloads the signed policy and live gates. attest()
    is a dedicated lock attestor, never the approval issuer or observation key.
    No claim, unlock or retry is possible through this interface.
    """
    req = _parse(request)
    _require(set(req) == {'stage','target','run','nonce','operation','expected'}
             and req['stage'] in _STAGES and req['operation'] in ('read','seal'))
    _text(_ID, req['nonce'])
    _text('[1-9][0-9]{0,18}[.]1', req['run'])
    _text(_SHA, req['target'])
    expected = {key:req[key] for key in ('stage','target','run','operation')}
    _require(authorized_context() == expected)
    started = time.monotonic()
    packet = current()
    release, grant = _validate(trust, req, packet)
    _require(type(fence) is lock.Fence and fence.grant == grant)
    _require(fence.check(release) == lock.intent(release))
    digest = lock._digest(packet)
    sealing = req['operation'] == 'seal'
    _require(req['expected'] == digest or (not sealing and req['expected'] == ''))
    _require(authorized_context() == expected and lock._digest(current()) == digest
             and time.monotonic() < started + _WINDOW)
    if sealing:
        _require(req['stage'] == 'seal')
        fence.seal(release)
    else:
        fence.check(release)
    _require(lock._digest(current()) == digest and time.time() < grant.expires)
    body = dict(request=req, packet=packet, phase='uncertain' if sealing else 'held')
    proof = attest(_LIVE, _raw(body))
    _require(authorized_context() == expected and lock._digest(current()) == digest and time.time() < grant.expires
             and time.monotonic() < started + _WINDOW)
    if not sealing:
        fence.check(release)
    else:
        fence.require_sealed(release)
    return _raw(dict(body=body, proof=b64encode(proof).decode('ascii')))


def _exchange(machine, request):
    # Only a command-specific channel. Never use FLY_API_TOKEN or SSH.
    url = f'https://api.machines.dev/v1/apps/con9sole-bartender/machines/{machine}/exec'
    data = _raw(dict(command=_COMMAND, stdin=request.decode('ascii'), timeout=_WINDOW))
    access = os.environ['C9_RELEASE_READBACK_EXEC']
    _require(access and not any(ch.isspace() and ch != ' ' for ch in access))
    req = urllib.request.Request(url, data=data, headers={
        'Authorization': 'Bearer ' + access, 'Content-Type': 'application/json'})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), github._NoRedirect())
    with opener.open(req, timeout=_WINDOW) as result:
        _require(result.geturl() == url and result.status == 200)
        data = result.read(65537)
    _require(len(data) <= 65536)
    row = json.loads(data, object_pairs_hook=_unique)
    _require(type(row['exit_code']) is int and row['exit_code'] == 0
             and row.get('exit_signal', 0) == 0 and row.get('stderr', '') == '')
    return row['stdout'].encode('ascii')


class RemoteFence:
    def __init__(self, trust, context):
        self.trust = trust
        self.context = context
        self.digest = ''
        self.sealed = False
        self.created = self.last = time.time()
        self.start = time.monotonic()
        obj = self._fetch('read')
        self.release, self.grant = _validate(trust, context, obj)
        self.commits = tuple(obj['mandate']['commits'])
        self.route = obj['mandate']['route']
        history._read_github(lock.intent(self.release), self.commits, obj['mandate']['ci_attempt'])

    def _fetch(self, op):
        _require(not self.sealed and _enrollment() == self.trust)
        if op == 'seal':
            self.sealed = True
        req = dict(self.context, operation=op, expected=self.digest, nonce=secrets.token_hex(16))
        start = time.monotonic()
        response = _parse(_exchange(self.trust.machine, _raw(req)))
        body = response['body']
        _verify_signature(self.trust.controller, _LIVE, _raw(body), b64decode(response['proof'], validate=True))
        _require(body['request'] == req and body['phase'] == ('held' if op == 'read' else 'uncertain')
                 and _enrollment() == self.trust)
        packet = body['packet']
        digest = lock._digest(packet)
        _require(not self.digest or self.digest == digest)
        self.digest = digest
        grant = packet['mandate']['grant']
        wall, mono = time.time(), time.monotonic()
        _require(grant['issued'] <= self.last <= wall < grant['expires']
                 and self.start <= start <= mono < start + _WINDOW
                 and mono < self.start + (grant['expires'] - self.created))
        self.last = wall
        return packet

    def check(self, release):
        _require(release == self.release and self.grant.scope == lock.scope(release))
        self._fetch('read')
        return lock.intent(release)

    def seal(self, release):
        _require(self.context['stage'] == 'seal' and self.grant.scope == lock.scope(release)
                 and release == self.release)
        self._fetch('seal')


def _enrollment():
    # Separate provisioning: only the independently enrolled root may pin
    # the two public keys. No fallback to the checkout, env or request.
    path = _INSTALL
    try:
        path.parent.lstat()
    except FileNotFoundError:
        return None
    _require(path.resolve(strict=True) == path)
    for item in (path.parent, path):
        mode = item.stat()
        _require(mode.st_uid == 0 and not mode.st_mode & 0o022)
    _require(stat.S_ISREG(mode.st_mode) and mode.st_nlink == 1 and mode.st_size <= 2048)
    trust = Trust(**_parse(path.read_bytes()))
    trust.validate()
    return trust


def read(stage, env):
    trust = _enrollment()
    if trust is None:
        return None
    return RemoteFence(trust, _context(env, stage))
