"""Dormant GitHub Actions identity verifier for machine observations.

Consumes an assertion in memory. No token request, credentials on disk, workflow
dispatch or approval API. The issuer key set is never taken from the caller.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import urllib.request

from scripts.voice_observation_authority import REPO, _WORKFLOW, _SHA, _require, _text
from scripts.voice_observation_readback import _unique
from core.voice_probe_ipc import PAIR_WINDOW

_ISSUER = 'https://token.actions.githubusercontent.com'
_JWKS = _ISSUER + '/.well-known/jwks'
_ID = '1057886080'
_OWNER = '232558228'
_SSL = '/usr/bin/openssl'
# Only the validated, public JWK modulus varies. Generate an RSA SubjectPublicKeyInfo.
_PUBLIC = """asn1=SEQUENCE:spki
[spki]
algorithm=SEQUENCE:algorithm
bits=BITWRAP,SEQUENCE:public
[algorithm]
oid=OID:rsaEncryption
parameters=NULL
[public]
n=INTEGER:0x{}
e=INTEGER:65537
"""


def _verify(modulus, message, signature):
    """Use system OpenSSL on both hosts. Only public key material goes to disk."""
    _require(256 <= len(modulus) <= 1024 and modulus[0] >= 128 and len(signature) == len(modulus))
    options = dict(cwd='/', env={'LC_ALL':'C'}, check=True, timeout=2,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with tempfile.TemporaryDirectory() as tmp:
        public, config = Path(tmp)/'public.der', Path(tmp)/'public.cnf'
        config.write_text(_PUBLIC.format(modulus.hex()), encoding='ascii')
        subprocess.run([_SSL, 'asn1parse', '-genconf', str(config), '-out', str(public), '-noout'],
                       stdin=subprocess.DEVNULL, **options)
        fd, write_fd = os.pipe()
        try:
            with os.fdopen(write_fd, 'wb') as dst:
                dst.write(signature)
            subprocess.run([_SSL, 'dgst', '-sha256', '-keyform', 'DER', '-verify', str(public),
                            '-signature', f'/dev/fd/{fd}'], input=message, pass_fds=(fd,), **options)
        finally:
            os.close(fd)


def _decode(value):
    _require(type(value) is str and re.fullmatch('[A-Za-z0-9_-]+', value))
    raw = base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))
    _require(base64.urlsafe_b64encode(raw).rstrip(b'=') == value.encode('ascii'))
    return raw


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _public_json(url):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    req = urllib.request.Request(url, headers={'Cache-Control':'no-cache'})
    with opener.open(req, timeout=2) as response:
        _require(response.status == 200 and response.geturl() == url)
        raw = response.read(131073)
    _require(len(raw) <= 131072)
    return json.loads(raw, object_pairs_hook=_unique)


def _keys():
    keys = _public_json(_JWKS)['keys']
    _require(type(keys) is list and 0 < len(keys) <= 32)
    return keys


def current_run(fields):
    """Read the latest attempt, never a cached artifact or historic attempt URL."""
    run, attempt = _text(r'[1-9][0-9]{0,18}\.[1-9][0-9]{0,8}', fields['attempt']).split('.')
    verifier = _text(_SHA, fields['verifier'])
    path = REPO + '/.github/workflows/voice-attest.yml@' + verifier
    data = _public_json(f'https://api.github.com/repos/{REPO}/actions/runs/{run}')
    _require(type(data['id']) is int and data['id'] == int(run)
             and type(data['run_attempt']) is int and data['run_attempt'] == int(attempt)
             and data['workflow_id'] == 195784690 and data['path'] == '.github/workflows/fly-deploy.yml'
             and data['status'] == 'in_progress' and data['conclusion'] is None
             and data['event'] == 'push' and data['head_branch'] == 'main'
             and data['head_sha'] == fields['target'])
    for name in ('repository', 'head_repository'):
        repo = data[name]
        _require(repo['id'] == int(_ID) and repo['full_name'] == REPO
                 and repo['owner']['id'] == int(_OWNER) and repo['private'] is False)
    refs = data['referenced_workflows']
    _require(type(refs) is list and len(refs) == 1
             and refs[0]['path'] == path and refs[0]['sha'] == verifier)


def _signature(compact):
    _require(type(compact) is bytes and 0 < len(compact) <= 16384)
    header, payload, proof = compact.decode('ascii').split('.')
    meta = json.loads(_decode(header), object_pairs_hook=_unique)
    _require(type(meta) is dict and set(meta) <= {'alg', 'kid', 'typ', 'x5t'}
             and meta['alg'] == 'RS256' and meta['typ'] == 'JWT')
    kid = _text(r'[a-zA-Z0-9_-]{1,128}', meta['kid'])
    signature = _decode(proof)
    key, = [k for k in _keys() if k['kid'] == kid]
    _require(key['use'] == 'sig' and key['alg'] == 'RS256' and key['kty'] == 'RSA')
    _require(_decode(key['e']) == b'\x01\x00\x01')
    _verify(_decode(key['n']), (header + '.' + payload).encode('ascii'), signature)
    claims = json.loads(_decode(payload), object_pairs_hook=_unique)
    _require(type(claims) is dict)
    return claims


def audience(scope):
    return 'urn:con9sole:voice-observation:v1:' + hashlib.sha256(scope).hexdigest()


def authenticate(compact, scope, fields):
    """Validate the pinned reusable job and exact controller challenge, not just the repo."""
    verifier_sha = _text(_SHA, fields['verifier'])
    claims = _signature(compact)
    run, attempt = fields['attempt'].split('.')
    expected = dict(iss=_ISSUER, aud=audience(scope), sub=fields['subject'],
                    repository=REPO, repository_id=_ID, repository_owner_id=_OWNER,
                    repository_owner=REPO.split('/')[0], repository_visibility='public',
                    event_name='push', ref='refs/heads/main', ref_type='branch',
                    runner_environment='github-hosted', sha=fields['target'],
                    run_id=run, run_attempt=attempt, workflow_ref=_WORKFLOW, workflow_sha=fields['target'],
                    job_workflow_ref=REPO + '/.github/workflows/voice-attest.yml@' + verifier_sha,
                    job_workflow_sha=verifier_sha)
    _require(all(claims[k] == v for k, v in expected.items()) and 'environment' not in claims
             and (claims.get('ref_protected') is True or claims.get('ref_protected') == 'true'))
    _text('[A-Za-z0-9_-]{16,128}', claims['jti'])
    iat, nbf, exp = (claims[k] for k in ('iat', 'nbf', 'exp'))
    now = time.time()
    _require(all(type(n) is int for n in (iat, nbf, exp)) and 0 < nbf <= now
             and 0 < iat <= now < min(exp, iat + PAIR_WINDOW))
    return iat, min(exp, iat + PAIR_WINDOW)
