"""Protected controller entry. No job-supplied command, retry or data rewind.

Only a separately enrolled supervisor may supply the independent live probes
and bounded Machine update transport. A successful send is not a healthy run.
"""
import asyncio
from dataclasses import dataclass, asdict
from enum import Enum
import hashlib

from scripts import automatic_release as auto, backup_runtime, release_control as wire, release_machine
from scripts import release_continuity, release_witness, voice_observation_identity as identity
from scripts.voice_observation_authority import _require, _text, _verify_signature
from scripts.voice_observation_readback import _read

_PURPOSE = 'con9sole.release.images.v3'
_REGISTRY = 'registry.fly.io/con9sole-bartender:git-'


class Result(Enum):
    STOPPED = 'no submission'
    RECONCILE = 'sealed or result uncertain'
    HEALTHY = 'target verified'
    RECOVERED = 'previous release verified'

    def __bool__(self):
        raise TypeError('Explicit verification required')


@dataclass(frozen=True)
class Check:
    running: str
    active: str
    results: tuple
    terminal: bool

    def validate(self, running, active):
        _require(self.terminal is True and self.running == running and self.active == active
                 and type(self.results) is tuple and len(self.results) == 9
                 and all(type(item) is bool for item in self.results))
        return all(self.results)


def image_document(trust, approver, policy, *, target, previous, recover, witness, supervisor, legacy):
    """Public input to an independent issuer. No private key or signing operation."""
    trust.validate()
    _text(wire._KEY, approver)
    _require(approver not in (trust.issuer, trust.controller) and type(recover) is bool
             and previous != target and witness != supervisor)
    for digest in (target, previous, witness, supervisor, legacy):
        _text('[a-f0-9]{64}', digest)
    authorities = hashlib.sha256(wire._raw(dict(trust=asdict(trust), approver=approver))).hexdigest()
    return wire._raw(dict(policy=hashlib.sha256(policy).hexdigest(), authorities=authorities,
                          target=target, previous=previous, recover=recover,
                          witness=witness, supervisor=supervisor, legacy=legacy))


def images(material):
    trust, policy, _ = material
    trust.validate()
    root = identity._folder(False)
    payload = _read(root/'release-images.json', 4096)
    _verify_signature(trust.issuer, _PURPOSE, payload, _read(root/'release-images.sig', 1024))
    value = wire._parse(payload)
    approver = identity._public(root.parent/'machine-approver.pub')
    _require(payload == image_document(trust, approver, policy, **{
        k: value[k] for k in ('target','previous','recover','witness','supervisor','legacy')}))
    return value


def request_digest(request, plan):
    return hashlib.sha256(wire._raw(dict(request=asdict(request), images=plan))).hexdigest()


def _image(sha, digest):
    return _REGISTRY + _text('[a-f0-9]{40}', sha) + '@sha256:' + _text('[a-f0-9]{64}', digest)


def _replace(host, request, before, after, last):
    """No build, scale-out, job arguments or command substitution."""
    command = ('flyctl', 'deploy', '--image', after, '--ha=false', '--update-only',
               '--only-machines', _text('[a-f0-9]{1,32}', request.machine),
               '--strategy', 'rolling', '--app', 'con9sole-bartender')
    last()
    _require(host.launch_once(command, request.volume, before, last) is True)


def _prepare(host, env):
    """Validate every external grant before spending an epoch on the migrated ledger."""
    witness = host.witness
    _require(type(witness) is release_witness.Remote and env['RESIDENT_ROUTE'] == 'image')
    material = auto._approval()
    trust, raw, signature = material
    _require(type(trust) is wire.Trust)
    trust.validate()
    _verify_signature(trust.issuer, auto._PURPOSE, raw, signature)
    plan = images(material)
    release_continuity.verify(trust, plan)
    witness.require_channel(plan)
    state = host.operations()
    mandate = auto.authority.read(state)
    _require(len({trust.issuer, trust.controller, identity.installation().public_key,
                  mandate.material[0]}) == 4)
    fence = auto._held(raw, witness)
    _require(fence.grant == mandate.grant)
    fields = auto._current(state, fence, env, material, mandate.material)
    _require(auto._route(env, fields, mandate.commits) == 'image')
    wire.github.current_run(dict(fields, verifier=auto.machine._policy()['verifier']))
    _require(release_machine.validate(host.machines()) == dict(machine=fields['machine'],
             persistent_volume=env['PERSISTENT_VOLUME'], rollback_image=fields['image']))
    previous = _image(fields['running'], plan['previous'])
    _require(fields['image'] in (previous, previous.split('@')[0])
             and host.running_image(fields['machine']) == previous)
    _require(host.inventory() == state.receiver and (state.receiver.machine, state.receiver.running,
             state.receiver.active) == (fields['machine'], fields['running'], fields['active']))
    auto._agent(trust)
    with fence._transaction() as db:
        prior = fence._check(db)
        _require(prior.phase == 'closed' and prior.epoch + 1 == fence.grant.epoch)
    latest = host.operations()
    mandate.check(latest)
    _require(host.witness is witness and images(material) == plan
             and auto._current(latest, fence, env, material, mandate.material) == fields)
    return fence, latest.release, material, plan


async def supervise(host, env):
    """Protected host only. Never adopt a held reservation or retry an uncertain transition."""
    try:
        env = dict(env)
        fence, release, material, plan = await asyncio.to_thread(_prepare, host, env)
    except Exception:
        return Result.STOPPED

    # From this point even a failing call may have advanced the independent high-water mark.
    try:
        await asyncio.to_thread(release_continuity.verify, material[0], plan)
        await asyncio.to_thread(fence.claim, release)
        result = await _run_reserved(host, env, original=fence, policy=material, pinned=plan)
        if result not in (Result.HEALTHY, Result.RECOVERED):
            return Result.RECONCILE
        # The peer must independently authorize terminal evidence and the closed
        # transition. A local health result alone cannot release the reservation.
        _require(host.witness is fence.authority and auto._approval() == material
                 and images(material) == plan)
        fence.require_sealed(release)
        release_continuity.verify(material[0], plan)
        fence.reconcile()
        with fence._transaction() as db:
            receipt = fence._check(db)
            _require(receipt.epoch == fence.grant.epoch and receipt.phase == 'closed')
        return result
    except Exception:
        return Result.RECONCILE


async def _run_reserved(host, env, *, original, policy, pinned):
    """One authenticated, image-only call. Keep the fence sealed for reconciliation."""
    prepared = []

    def dispatch(request, approved, fence, release, final):
        _require(not prepared and request.route == 'image' and approved == material)
        _require(fence.authority is original.authority is host.witness
                 and fence.identity == original.identity and fence.grant == original.grant
                 and policy == approved and pinned == plan)
        previous = _image(request.previous, plan['previous'])
        candidate = _image(request.target, plan['target'])
        _require(request.previous_image in (previous, previous.split('@')[0]))
        binding = request_digest(request, plan)
        sealed = fence.authority.read()
        _require(sealed.phase == 'uncertain' and sealed.epoch == fence.grant.epoch)

        def live(expected):
            record = release_machine.validate(host.machines())
            _require(record['machine'] == request.machine and record['persistent_volume'] == request.volume)
            _require(record['rollback_image'] in (expected, expected.split('@')[0])
                     and host.running_image(request.machine) == expected)

        def active():
            release_continuity.verify(material[0], plan)
            _require(auto._approval() == approved and images(approved) == plan)
            fence.require_sealed(release)
            _require(host.witness.read() == sealed)

        active()
        live(previous)
        host.witness.consume(sealed, binding)

        def can_send():
            request.require_fresh()
            live(previous)
            active()
            final()
            request.require_fresh()

        # Transport must enforce the same deadline at the last synchronous
        # boundary, verify the pinned source version, and never retry.
        _replace(host, request, previous, candidate, can_send)
        prepared.append((request, active, live, sealed, binding, previous, candidate))
        return True

    try:
        _require(type(host.witness) is release_witness.Remote and env['RESIDENT_ROUTE'] == 'image')
        material = auto._approval()
        plan = images(material)
        _require(original.authority is host.witness and policy == material and pinned == plan)
    except Exception:
        return Result.STOPPED
    result = await auto.handoff(host, env, dispatch=dispatch)
    if result is auto.Outcome.STOPPED:
        return Result.STOPPED
    if result is not auto.Outcome.SUBMITTED:
        return Result.RECONCILE
    try:
        (request, active, live, sealed, binding, previous, candidate), = prepared
        def readback(image, *, recovery=False):
            live(image)
            _require(host.witness is original.authority and host.witness.pin == plan['witness'])
            host.witness.after_update(sealed, binding, recovery=recovery)
            active()
            live(image)

        def check(image, running, feature):
            live(image)
            report = host.health(request.machine, image, binding)
            _require(type(report) is Check)
            passed = report.validate(running, feature)
            live(image)
            return passed

        readback(candidate)
        if check(candidate, request.target, request.target):
            def rotation_guard():
                active()
                live(candidate)
                current = host.inventory()
                _require(type(current) is auto.machine.Receiver and current.healthy is True
                         and (current.machine, current.running, current.active)
                         == (request.machine, request.target, request.target))
            rotation_guard()
            backup_runtime.rotate_retained(host.data, request.target, request.manifest, rotation_guard)
            rotation_guard()
            return Result.HEALTHY
        _require(plan['recover'] is True)

        def can_restore():
            active()
            _require(not check(candidate, request.target, request.target))
            # Separate live, version-specific recovery gates are required.
            # Includes voice, plans, receipt compatibility and current cost.
            _require(host.recovery_ready(request, candidate, previous) is True)
            live(candidate)
            active()

        can_restore()
        host.witness.consume(sealed, binding, recovery=True)
        _replace(host, request, candidate, previous, can_restore)
        readback(previous, recovery=True)
        _require(check(previous, request.previous, request.previous_active))
        receiver = host.inventory()
        _require(type(receiver) is auto.machine.Receiver and receiver.healthy is True
                 and (receiver.machine, receiver.running, receiver.active)
                 == (request.machine, request.previous, request.previous_active))
        return Result.RECOVERED
    except Exception:
        return Result.RECONCILE
