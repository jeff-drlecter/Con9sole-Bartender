"""Lab-only issuer and verifier. No production keys, network access or native payloads."""
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import tempfile

from .handoff import CHAIN, POLICY, REPO, Switch, verified
from .journal import SnapshotMismatch
from .publisher import LOGIN, OWNER, REPOSITORY_ID


def context(head, run, attempt, actor, trigger, repo_id):
    # These fields come from the workflow, never from the restored volume.
    if (not re.fullmatch('[a-f0-9]{40}', head)
            or not all(re.fullmatch('[1-9][0-9]{0,19}', n) for n in (run, attempt))
            or (actor, trigger, repo_id) != (str(OWNER), LOGIN, str(REPOSITORY_ID))):
        raise ValueError('wrong lab publisher or run')
    return ('c932-lab-v1', REPO, repo_id, actor, trigger, head, run, attempt)


def message(scope, receipt):
    return json.dumps([scope, asdict(receipt)], sort_keys=True, separators=(',', ':')).encode()


def openssl(*args, data=b''):
    return subprocess.run(['openssl', *args], input=data, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=4, check=True).stdout


def issue(scope):
    # Disposable fixture only. The issuer deletes its private key before either
    # ranking worker can start. The restore job receives only public material.
    with tempfile.TemporaryDirectory() as tmp:
        key = str(Path(tmp) / 'test-key')
        openssl('ecparam', '-name', 'prime256v1', '-genkey', '-noout', '-out', key)
        public = openssl('pkey', '-in', key, '-pubout')
        signatures = tuple(openssl('dgst', '-sha256', '-sign', key, data=message(scope, r))
                           for r in CHAIN)
    return public, signatures


@dataclass(frozen=True)
class Authority:
    scope: tuple
    public: bytes
    signatures: tuple

    def verify(self, receipt):
        signature = self.signatures[CHAIN.index(receipt)]
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / 'public'
            sig = Path(tmp) / 'signature'
            key.write_bytes(self.public)
            sig.write_bytes(signature)
            try:
                openssl('dgst', '-sha256', '-verify', str(key), '-signature', str(sig),
                        data=message(self.scope, receipt))
            except subprocess.CalledProcessError as error:
                raise ValueError('unverified release') from error


class SignedSwitch(Switch):
    """The checkpoint and public key are supplied separately from the backup."""

    def __init__(self, image, *, authority, expected):
        super().__init__(image)
        self.authority = authority
        self.expected = expected
        self.policy = POLICY + json.dumps(authority.scope) + sha256(authority.public).hexdigest()

    def checkpoint(self):
        return f'{self.journal.count}:{self.journal.checksum.hexdigest()}'

    def check_history(self, create):
        if create:
            if self.expected is not None:
                raise SnapshotMismatch('cannot reset an existing release')
        elif self.expected != self.checkpoint():
            raise SnapshotMismatch('external checkpoint mismatch')

    def validate(self, receipt, raw):
        weights = verified(receipt, raw)
        self.authority.verify(receipt)
        return weights
