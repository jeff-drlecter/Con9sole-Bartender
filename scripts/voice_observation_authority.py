"""Controller-side verifier for private observations only.

No signing, provisioning, dispatch, deployment or manual IPC API. The controller
owns the trust root, ledger and live readback adapters, never the request.
"""
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import tempfile
import time

from core.voice_probe_ipc import PAIR_WINDOW
from scripts.emergency_voice_release import REPO
from scripts.voice_compare import identity


# No production trust root installed by this change. Never take any of these
# from a PR, environment variable, receipt, CLI option or workflow input.
@dataclass(frozen=True)
class Installation:
    public_key: str
    store: Path
    generation: str
    channel: str | None = None


_INSTALLATION: Installation | None = None
_NAMESPACE = 'con9sole.private-voice.observation.v1'
_WORKFLOW = REPO + '/.github/workflows/fly-deploy.yml@refs/heads/main'
_SCHEMA = """CREATE TABLE observations (
    attempt TEXT PRIMARY KEY, claim TEXT NOT NULL UNIQUE,
    approval TEXT NOT NULL UNIQUE, digest TEXT NOT NULL UNIQUE
) WITHOUT ROWID"""
_GENERATION = 'CREATE TABLE generation (value TEXT PRIMARY KEY) WITHOUT ROWID'
_SHA = '[0-9a-f]{40}'
_ID = '[0-9a-f]{32}'
_CLAIM = '[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}'


def _require(ok):
    if not ok:
        raise ValueError('observation unavailable')


def _text(pattern, value):
    _require(type(value) is str and re.fullmatch(pattern, value)
             and value != '0' * len(value))
    return value


@dataclass(frozen=True)
class Permit:
    approval: str
    issued: int
    expires: int
    signature: bytes


@dataclass(frozen=True)
class Evidence:
    """Independent readbacks from the controller, not submitted by the signer."""
    runner: dict
    lock: dict
    active: str
    head: str
    ci_head: str
    ci_run: int
    review_head: str
    review: str
    admin_session: str  # ephemeral random binding, never a Discord ID
    plan: str
    gates: dict


def _common(evidence):
    gate = evidence.lock
    row = gate['holder']
    _require(gate['scope'] == 'work' and gate['state'] == row['phase'] == 'held'
             and gate['missing'] == [] and gate['actor'] == row['owner'] and gate['latest'] == row)
    return _binding(evidence, row)


def _binding(evidence, row):
    """Canonical release fields only. Callers must separately establish actual ownership."""
    env = evidence.runner
    _require(env['GITHUB_REPOSITORY'] == REPO and env['GITHUB_REF'] == 'refs/heads/main'
             and env['GITHUB_REF_PROTECTED'] == 'true' and env['GITHUB_EVENT_NAME'] == 'push'
             and env['GITHUB_WORKFLOW_REF'] == _WORKFLOW
             and env['GITHUB_WORKFLOW_SHA'] == env['GITHUB_SHA']
             and env['REQUEST'] == 'ordinary' and not env.get('CANDIDATE'))
    target, running, machine, attempt = identity(env)
    _require(target != running and machine != '0' * len(machine))
    _require(row['candidate'] == evidence.head == evidence.ci_head == evidence.review_head
             and type(row['pr']) is int and row['pr'] > 0
             and type(evidence.ci_run) is int and evidence.ci_run > 0)
    for name in ('merge_tree_matches', 'ci_success', 'review_passed', 'readiness', 'cost', 'rollback'):
        _require(evidence.gates[name] is True)
    # Canonical bytes are reconstructed from trusted sources on every check.
    # No generic "approved" flag, transferable private reply or caller-supplied key.
    return dict(workflow=_WORKFLOW, mode='ordinary-push',
                  claim=_text(_CLAIM, row['claim']), operator=_text('[A-Za-z0-9_-]{1,64}', row['owner']),
                  ticket=_text('C9-[1-9][0-9]{0,8}', row['ticket']), pr=row['pr'],
                  head=_text(_SHA, evidence.head), target=target, running=running, image=env['IMAGE'],
                  active=_text(_SHA, evidence.active), machine=machine, attempt=attempt,
                  ci=evidence.ci_run, verification=_text('[a-zA-Z0-9_-]{1,80}', evidence.review),
                  plan=_text('[0-9a-f]{64}', evidence.plan))


def _payload(installation, permit, evidence):
    for name in ('approval_current', 'admin_premerge', 'admin_prerelease'):
        _require(evidence.gates[name] is True)
    fields = _common(evidence)
    fields.update(purpose=_NAMESPACE, generation=_text(_ID, installation.generation),
                  approval=_text(_ID, permit.approval), issued=permit.issued, expires=permit.expires,
                  admin_session=_text(_ID, evidence.admin_session))
    if installation.channel is not None:
        fields['channel'] = _text('[0-9a-f]{64}', installation.channel)
        fields['issuer'] = hashlib.sha256(installation.public_key.encode('ascii')).hexdigest()
    return json.dumps(fields, sort_keys=True, separators=(',', ':')).encode('ascii')


def _verify(installation, payload, signature):
    _verify_signature(installation.public_key, _NAMESPACE, payload, signature)


def _verify_signature(key, namespace, payload, signature):
    _text(r'ssh-ed25519 [A-Za-z0-9+/]{68}', key)
    _require(type(signature) is bytes and 0 < len(signature) <= 1024)
    with tempfile.TemporaryDirectory() as tmp:
        signers, proof = Path(tmp) / 'signers', Path(tmp) / 'proof'
        signers.write_text(f'owner {key}\n', encoding='ascii')
        proof.write_bytes(signature)
        subprocess.run(['/usr/bin/ssh-keygen', '-Y', 'verify', '-f', str(signers),
                        '-I', 'owner', '-n', namespace, '-s', str(proof)],
                       input=payload, check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=2, env={'LC_ALL': 'C'})


def _private(path, kind):
    info = path.lstat()
    _require(kind(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077)
    if stat.S_ISREG(info.st_mode):
        _require(info.st_nlink == 1)
    return info.st_dev, info.st_ino


def _store(installation):
    path = installation.store
    _require(path.is_absolute() and path.resolve(strict=True) == path)
    _private(path.parent, stat.S_ISDIR)
    return _private(path, stat.S_ISREG)


def _consume(installation, payload):
    """One irreversible admission per claim, approval AND run.attempt, before sampling."""
    file_id = _store(installation)
    fields = json.loads(payload)
    # A second short writer can overlap the winner's post-commit readback.
    # Wait only for the local file lock, inside the original time bounds.
    with closing(sqlite3.connect(installation.store.as_uri() + '?mode=rw', uri=True,
                                 timeout=0.1, isolation_level=None)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('PRAGMA fullfsync=ON')
        db.execute('PRAGMA synchronous=EXTRA')
        db.execute('BEGIN IMMEDIATE')
        _require(db.execute('PRAGMA journal_mode').fetchone() == ('delete',))
        _require(db.execute('PRAGMA quick_check').fetchall() == [('ok',)])
        _require(sorted(r[0] for r in db.execute(
            'SELECT sql FROM sqlite_master WHERE sql IS NOT NULL')) == sorted((_GENERATION, _SCHEMA)))
        _require(db.execute('SELECT value FROM generation').fetchall() == [(installation.generation,)])
        db.execute('INSERT INTO observations VALUES (?,?,?,?)',
                   (fields['attempt'], fields['claim'], fields['approval'], hashlib.sha256(payload).hexdigest()))
        db.execute('COMMIT')
    _require(_store(installation) == file_id)
    return file_id


def _check_receipt(installation, file_id, payload):
    _require(_store(installation) == file_id)
    fields = json.loads(payload)
    with closing(sqlite3.connect(installation.store.as_uri() + '?mode=ro',
                                 uri=True, timeout=0.1)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        _require(db.execute('SELECT value FROM generation').fetchall() == [(installation.generation,)])
        _require(db.execute('SELECT digest FROM observations WHERE attempt=?',
                            (fields['attempt'],)).fetchall() == [(hashlib.sha256(payload).hexdigest(),)])
    _require(_store(installation) == file_id)
    return fields


class Admission:
    """One-shot binding. No serializable result, and no cutover permissions."""
    def __init__(self, permit, readback, *, installation_readback=None):
        self._pid = os.getpid()
        self._permit = permit
        self._read = readback
        self._root = installation_readback or (lambda: _INSTALLATION)
        self._installation = self._root()
        self._last = self._start = time.monotonic()
        self._wall = 0
        self._payload = None
        self._file = None

    def _check(self):
        self.ensure_fresh()
        current = self._read()
        payload = _payload(self._installation, self._permit, current)
        self.ensure_fresh()
        return payload

    def ensure_fresh(self):
        root, permit = self._installation, self._permit
        _require(root is not None and root == self._root() and self._pid == os.getpid())
        now, wall = time.monotonic(), time.time()
        _require(type(permit.issued) is int and type(permit.expires) is int
                 and permit.issued <= wall < permit.expires <= permit.issued + PAIR_WINDOW
                 and self._wall <= wall and self._last <= now < self._start + PAIR_WINDOW)
        self._last, self._wall = now, wall

    def begin(self):
        _require(self._payload is None)
        self._payload = self._check()
        _verify(self._installation, self._payload, self._permit.signature)
        _require(self._check() == self._payload)
        self._file = _consume(self._installation, self._payload)
        return self.recheck()

    def recheck(self):
        _require(self._file is not None)
        fields = _check_receipt(self._installation, self._file, self._payload)
        _require(self._check() == self._payload)
        return fields
