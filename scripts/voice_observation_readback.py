"""Read-only controller adapters. No lock acquisition, grant creation or release API."""
from dataclasses import replace
import json
import os
import stat
import subprocess
import sys
import time

from core.voice_probe_ipc import PAIR_WINDOW
from scripts import voice_observation_authority as auth
from scripts import voice_observation_identity as identity
from scripts.voice_observation_authority import _private, _require, _text

_APPROVAL = 'con9sole.private-voice.approval.v1'


def _unique(items):
    result = dict(items)
    _require(len(result) == len(items))
    return result


def _environment():
    return {'LC_ALL': 'C', 'CODEX_THREAD_ID': os.environ['CODEX_THREAD_ID']}


def lock_status():
    """Use only the installed status command and inherited thread identity."""
    directory = identity._CONTROLLER.parent
    _require(directory.is_absolute() and directory.resolve(strict=True) == directory)
    _private(directory, stat.S_ISDIR)
    gate = directory/'gate.py'
    before = _private(gate, stat.S_ISREG)
    result = subprocess.run(
        [sys.executable, '-I', '-B', str(gate), 'status'],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=1, check=True, start_new_session=True,
        env=_environment())
    _require(len(result.stdout) <= 32768 and _private(gate, stat.S_ISREG) == before)
    status = json.loads(result.stdout, object_pairs_hook=_unique)
    _require(status['scope'] == 'work' and status['missing'] == [])
    _text('[A-Za-z0-9_-]{1,64}', status['actor'])
    return status


def _held():
    status = lock_status()
    row = status['holder']
    _require(status['state'] == 'held' and type(row) is dict and status['latest'] == row
             and row['phase'] == 'held' and row['owner'] == status['actor'])
    return status


def _read(path, limit):
    before = _private(path, stat.S_ISREG)
    with path.open('rb') as src:
        data = src.read(limit + 1)
    _require(0 < len(data) <= limit and before == _private(path, stat.S_ISREG))
    return data


def _grant():
    root = identity._folder(False)
    key = _text(r'ssh-ed25519 [A-Za-z0-9+/]{68}', identity._public(root/'approver.pub'))
    return key, _read(root/'approval.json', 4096), _read(root/'approval.sig', 1024)


class Readback:
    """One stream. The operations adapter supplies current evidence, never a grant."""
    def __init__(self, operations):
        self._operations = operations
        self._first = None

    def __call__(self):
        # Discard any lock snapshot supplied by the operations adapter.
        evidence = self._operations()
        _require(type(evidence) is auth.Evidence)
        installation = identity.installation()
        grant = _grant()
        owner, canonical, proof = grant
        _require(owner != installation.public_key and self._first in (None, grant))
        fields = json.loads(canonical, object_pairs_hook=_unique)
        permit = auth.Permit(fields['approval'], fields['issued'], fields['expires'], b'')
        _require(type(permit.issued) is int and type(permit.expires) is int
                 and permit.issued <= time.time() < permit.expires <= permit.issued + PAIR_WINDOW)
        auth._verify_signature(owner, _APPROVAL, canonical, proof)
        evidence = replace(evidence, lock=_held())
        _require(auth._payload(installation, permit, evidence) == canonical)
        _require(grant == _grant() and installation == identity.installation()
                 and permit.issued <= time.time() < permit.expires)
        self._first = grant
        return identity.Approval(permit.approval, permit.issued, permit.expires,
                                 identity._pin(canonical)), evidence
