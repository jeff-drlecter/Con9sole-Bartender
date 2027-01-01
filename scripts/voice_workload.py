"""Dormant GitHub Actions identity verifier for machine observations.

Consumes an assertion in memory. No token request, credentials on disk, workflow
dispatch or approval API. The issuer key set is never taken from the caller.
"""
import base64
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.request

from scripts.voice_observation_authority import REPO, _WORKFLOW, _SHA, _require, _text
from scripts.voice_observation_readback import _unique
from core.voice_probe_ipc import PAIR_WINDOW

_ISSUER = 'https://token.actions.githubusercontent.com'
_JWKS = _ISSUER + '/.well-known/jwks'
_ID = '1057886080'
_OWNER = '232558228'
_NODE = Path('/opt/homebrew/bin/node' if sys.platform == 'darwin' else '/usr/bin/node')
# Run only on the verifier, outside the Bot. Use the runtime's native JWK importer
# and RS256 verification. No candidate code, shell, ambient options or token argv.
_VERIFY = """
const c = require('node:crypto'), fs = require('node:fs');
const [jwk, text, proof] = JSON.parse(fs.readFileSync(0, 'ascii'));
const key = c.createPublicKey({key: jwk, format: 'jwk'});
if (key.asymmetricKeyType !== 'rsa' || !(key.asymmetricKeyDetails.modulusLength >= 2048) ||
    !c.verify('RSA-SHA256', Buffer.from(text, 'ascii'),
      {key, padding:c.constants.RSA_PKCS1_PADDING}, Buffer.from(proof,'base64url'))) process.exit(1);
"""


def _decode(value):
    _require(type(value) is str and re.fullmatch('[A-Za-z0-9_-]+', value))
    raw = base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))
    _require(base64.urlsafe_b64encode(raw).rstrip(b'=') == value.encode('ascii'))
    return raw


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _keys():
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open(_JWKS, timeout=2) as response:
        _require(response.status == 200 and response.geturl() == _JWKS)
        raw = response.read(131073)
    _require(len(raw) <= 131072)
    keys = json.loads(raw, object_pairs_hook=_unique)['keys']
    _require(type(keys) is list and 0 < len(keys) <= 32)
    return keys


def _signature(compact):
    _require(type(compact) is bytes and 0 < len(compact) <= 16384)
    header, payload, proof = compact.decode('ascii').split('.')
    meta = json.loads(_decode(header), object_pairs_hook=_unique)
    _require(type(meta) is dict and set(meta) <= {'alg', 'kid', 'typ', 'x5t'}
             and meta['alg'] == 'RS256' and meta['typ'] == 'JWT')
    kid = _text(r'[a-zA-Z0-9_-]{1,128}', meta['kid'])
    _decode(proof)
    key, = [k for k in _keys() if k['kid'] == kid]
    _require(key['use'] == 'sig' and key['alg'] == 'RS256' and key['kty'] == 'RSA')
    jwk = {name: key[name] for name in ('kty', 'n', 'e')}
    _require(256 <= len(_decode(jwk['n'])) <= 1024 and _decode(jwk['e']) == b'\x01\x00\x01')
    packet = json.dumps([jwk, header + '.' + payload, proof]).encode('ascii')
    subprocess.run([str(_NODE), '-e', _VERIFY], input=packet, cwd='/', env={'LC_ALL': 'C'},
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=2)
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
