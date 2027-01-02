"""Witness-side admission for an already enrolled, independent protected host.

The transport supplies only a requested transition. The witness reads its
own signed artifacts, prior history and live probes. No ledger initialization,
privileged commands, issuer keys or job-provided paths.
"""
from dataclasses import asdict
import hashlib
import json
import time

from scripts import automatic_release as auto, release_control as wire
from scripts import release_dispatch as dispatch, release_witness as witness, voice_fence as lock
from scripts.voice_observation_authority import _require, _text, _verify_signature


def _marks(previous, grant, fields):
    """Reproduce the sole ledger's exact hashes without accepting a peer snapshot."""
    history = hashlib.sha256()
    _require(type(previous) is tuple and len(previous) + 1 == grant.epoch)
    for i, row in enumerate(previous, 1):
        _require(type(row) is tuple and len(row) == 6 and row[0] == i and row[-1] == 'closed')
        _require(row[1] != fields['claim'] and row[2] != grant.approval and row[3] != fields['attempt']
                 and row[4] != grant.scope)
        history.update(json.dumps(row, separators=(',', ':')).encode())
    marks = {'prior': lock.Witness(grant.generation, len(previous), 'closed', history.hexdigest(), True)}
    for phase in ('held', 'uncertain', 'closed'):
        record = (grant.epoch, fields['claim'], grant.approval, fields['attempt'], grant.scope, phase)
        digest = history.copy()
        digest.update(json.dumps(record, separators=(',', ':')).encode())
        marks[phase] = lock.Witness(grant.generation, grant.epoch, phase, digest.hexdigest(), True)
    return marks


def enrolled_store(path, host, env, previous):
    """Open for one exact run. All arguments come from the witness supervisor.

    operations() returns the original approved context with live gate readbacks.
    request() independently obtains the verified sealed request, never via TLS
    command arguments. Reopen after interruption only to reconcile the same
    plan. An expired or revoked mandate cannot authorize automated cleanup.
    """
    env = dict(env)
    _require(env['RESIDENT_ROUTE'] == 'image')
    material = auto._approval()
    trust, raw, signature = material
    _require(type(trust) is wire.Trust)
    trust.validate()
    _verify_signature(trust.issuer, auto._PURPOSE, raw, signature)
    plan = dispatch.images(material)
    state = host.operations()
    mandate = auto.authority.read(state)
    key = auto.identity.installation().public_key
    _require(len({trust.issuer, trust.controller, key, mandate.material[0]}) == 4)
    fields = auto._current(state, mandate, env, material, mandate.material)
    grant = mandate.grant
    _require(grant.scope == lock.scope(state.release))
    marks = _marks(previous, grant, fields)
    wire.github.current_run(dict(fields, verifier=auto.machine._policy()['verifier']))
    policy = hashlib.sha256(wire._raw(dict(images=plan, trust=asdict(trust),
                            observer=key, approver=mandate.material[0]))).hexdigest()
    old = dispatch._image(fields['running'], plan['previous'])
    new = dispatch._image(fields['target'], plan['target'])
    _require(fields['image'] in (old, old.split('@')[0]))
    volume = env['PERSISTENT_VOLUME']
    began, wall = time.monotonic(), time.time()
    deadline = began + (grant.expires - wall)

    def current():
        live = host.operations()
        mandate.check(live)
        _require(auto._current(live, mandate, env, material, mandate.material) == fields
                 and dispatch.images(material) == plan and auto.identity.installation().public_key == key)
        _require(wall <= time.time() < grant.expires and began <= time.monotonic() < deadline)

    def inventory(expected):
        record = dispatch.release_machine.validate(host.machines())
        _require(record['machine'] == fields['machine'] and record['persistent_volume'] == volume
                 and record['rollback_image'] in (expected, expected.split('@')[0])
                 and host.running_image(fields['machine']) == expected)

    def health(image, running, active, binding):
        inventory(image)
        check = host.health(fields['machine'], image, binding)
        _require(type(check) is dispatch.Check)
        result = check.validate(running, active)
        inventory(image)
        return result

    def authorize(op, before, after, sent, recovered):
        current()
        if op == 'advance' and after.phase != 'closed':
            _require((before, after) in ((marks['prior'], marks['held']),
                                         (marks['held'], marks['uncertain'])))
            inventory(old)
        else:
            _require(before == marks['uncertain'] and after == (marks['closed'] if op == 'advance' else before))
            req = host.request()
            _require(type(req) is auto.Request and req.route == 'image' and req.volume == volume
                     and (req.machine, req.target, req.previous, req.previous_active, req.previous_image,
                          req.attempt, req.plan) == (fields['machine'], fields['target'], fields['running'],
                          fields['active'], fields['image'], fields['attempt'], fields['plan']))
            _text('[a-f0-9]{64}', req.manifest)
            _require(sent == dispatch.request_digest(req, plan))
            if recovered:
                _require(plan['recover'] is True)
            if op == 'send':
                _require(not recovered)
                inventory(old)
            elif op == 'readback':
                inventory(old if recovered else new)
            elif op == 'recover':
                _require(recovered and not health(new, fields['target'], fields['target'], sent))
                _require(host.recovery_ready(req, new, old) is True)
                inventory(new)
            else:
                _require(op in ('terminal', 'advance'))
                if recovered:
                    _require(health(old, fields['running'], fields['active'], sent))
                else:
                    _require(health(new, fields['target'], fields['target'], sent))
        current()
        if op == 'send':
            # Controller monotonic timestamps are meaningless on this host.
            _require(req.checked_wall <= time.time() < req.expires <= grant.expires)
        return True

    current()
    return witness.Store(path, trust.generation, authorize, policy=policy, client_pin=plan['supervisor'])
