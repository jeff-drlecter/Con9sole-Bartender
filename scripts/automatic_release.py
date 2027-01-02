"""Protected-host handoff for a separately authorised ordinary release.

No CLI, default submitter, deployment credential or change to the active
workflow. The host owns every adapter. Neither the Actions caller nor the
observer can supply a target, sign a release or acknowledge the v2 waiter.
"""
import asyncio
from dataclasses import asdict, dataclass
from enum import Enum
import hashlib
import json
import time

from core.voice_probe_ipc import MANUAL_CONFIRM, MANUAL_FRESH, PAIR_WINDOW
from scripts import backup_runtime, inspect_round_readiness, release_admission, release_control, resident_release
from scripts import voice_direct, voice_fence, voice_machine_observation as machine
from scripts import voice_observation_identity as identity, voice_observation_readback as readback
from scripts import voice_release_authority as authority
from scripts.voice_cutover import REPLY_WINDOW
from scripts.voice_observation import Finding
from scripts.voice_observation_authority import _require, _verify_signature

_PURPOSE = 'con9sole.release.automatic.v1'


class Outcome(Enum):
    STOPPED = 'no submission'
    UNCERTAIN = 'reconcile before any further action'
    SUBMITTED = 'verify deployment and health separately'

    def __bool__(self):
        raise TypeError('Handoff is not deployment evidence')


def _manifest(folder, fields, *, written=None):
    """Reopen the normal backup, never use the diagnostic copy for rollback."""
    marker = folder / 'manifest.json'
    _require(folder.resolve(strict=True) == folder and not marker.is_symlink())
    raw = marker.read_bytes()
    data = json.loads(raw, object_pairs_hook=readback._unique)
    _require(data['target_sha'] == fields['target'] and data['ready'] is True
             and data['pruned_backups'] == 0 and 'observation' not in data)
    plan, = [f['sha256'] for f in data['files'] if f['path'] == 'squad_plans.json']
    _require(plan == fields['plan'])
    if written is not None:
        # backup() just reopened and hashed every store. Pin its actual return
        # to the published marker instead of immediately hashing them again.
        _require(written['reserve_pruned'] == 0 and type(written['reserve_pruned']) is int)
        expected = {k: v for k, v in written.items() if k not in ('reserve_pruned', 'prune_limit')}
        _require(release_control._raw(data) == release_control._raw(expected))
    else:
        backup_runtime.verified_backup_bytes(folder)
        _require(marker.read_bytes() == raw)
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class Request:
    target: str
    machine: str
    attempt: str
    route: str
    manifest: str
    plan: str
    deadline: float
    expires: float
    checked_wall: float
    checked_mono: float

    def require_fresh(self):
        """Also called by the protected adapter immediately at the send."""
        _require(self.checked_wall <= time.time() < self.expires
                 and self.checked_mono <= time.monotonic() < self.deadline)


def _approval():
    folder = identity._folder(False)
    return (release_control._enrollment(), readback._read(folder/'automatic-release.json', 8192),
            readback._read(folder/'automatic-release.sig', 1024))


def _policy(state, grant, observation, route, before, enabled):
    return release_control._raw(dict(
        purpose=_PURPOSE, grant=asdict(grant), release=voice_fence.intent(state.release),
        observation=hashlib.sha256(observation).hexdigest(), route=route, before=before,
        enabled=enabled, premerge=state.premerge, prerelease=state.prerelease))


def _route(env, fields, commits):
    before = env['RESIDENT_BEFORE']
    release_admission._history(fields, before, commits)
    wire = resident_release.plan(env)
    if wire is not None:
        _require(fields['active'] == before)
    return 'feature' if wire is not None else 'image'


def _current(state, fence, env, material, observation):
    machine.require_evidence(state)
    _require(_approval() == material and authority._material() == observation)
    release = state.release
    fields = voice_fence.intent(release)
    _require(release.gates['approval_current'] is True and release.gates['range_authorized'] is True
             and release.gates['production_protected'] is True and release.gates['single_machine'] is True
             and 'admin_premerge' not in release.gates and 'admin_prerelease' not in release.gates)
    context = release_control._context(env, 'seal')
    _require(context['target'] == fields['target'] and context['run'] == fields['attempt']
             and all(env[k] == v for k, v in release.runner.items()))
    trust, raw, _ = material
    _require(trust.machine == fields['machine'] and fence.grant.generation == trust.generation)
    _require(raw == _policy(state, fence.grant, observation[1], env['RESIDENT_ROUTE'],
                            env['RESIDENT_BEFORE'], env['RESIDENT_ENABLED']))
    return fields


def _deadline(window):
    _require(window.began <= window.first <= window.restored <= window.sample
             < window.restored + REPLY_WINDOW)
    return min(window.began + PAIR_WINDOW, window.restored + MANUAL_CONFIRM,
               window.restored + MANUAL_FRESH, window.sample + REPLY_WINDOW)


def _request(window, fence, fields, route, manifest):
    # Sample monotonic first. Time spent reading either clock cannot extend
    # the absolute OIDC expiry or the lifetime of the independent grant.
    mono, wall = time.monotonic(), time.time()
    expires = min(window.expires, fence.grant.expires)
    _require(window.last <= wall < expires and window.sample <= mono)
    deadline = min(_deadline(window), mono + (expires - wall),
                   fence.start + (fence.grant.expires - fence.created))
    _require(mono < deadline)
    return Request(fields['target'], fields['machine'], fields['attempt'], route,
                   manifest, fields['plan'], deadline, expires, wall, mono)


async def handoff(host, fence, env):
    """One protected controller call. A lost submit reply is never retried.

    The trusted host pins the data root. The job cannot supply paths.
    coverage() must track the same challenge and invalidate on *any* intervening voice/scope change.
    submit() must call request.require_fresh() after its last live readback
    immediately before the synchronous single send. Never enqueue.
    """
    sealing = False
    try:
        _require(type(fence) is voice_fence.Fence)
        env = dict(env)
        async with asyncio.timeout(REPLY_WINDOW):
            material = await asyncio.to_thread(_approval)
            trust, raw, signature = material
            _require(type(trust) is release_control.Trust)
            trust.validate()
            observation = await asyncio.to_thread(authority._material)
            root = await asyncio.to_thread(identity.installation)
            _require(len({trust.issuer, trust.controller, root.public_key, observation[0]}) == 4)
            await asyncio.to_thread(_verify_signature, trust.issuer, _PURPOSE, raw, signature)
            state = await asyncio.to_thread(host.operations)
            fields = _current(state, fence, env, material, observation)
            _require(fence.check(state.release) == fields)
            # voice_direct independently verifies this exact observation mandate,
            # including GitHub history and CI, before accepting the workload.
            commits = tuple(release_control._parse(observation[1])['commits'])
            route = await asyncio.to_thread(_route, env, fields, commits)
            _require(route == env['RESIDENT_ROUTE'])

        def operations():
            latest = host.operations()
            _require(_current(latest, fence, env, material, observation) == fields)
            return latest

        copies, samples = [], []

        async def archive(target, challenge):
            _require(not copies and target == fields['target'])
            normal, written = await asyncio.to_thread(
                backup_runtime.backup, host.data, target, reserve_comparison=True)
            manifest = await asyncio.to_thread(_manifest, normal, fields, written=written)
            copies.append((normal, manifest))
            operations()
            fence.check(state.release)
            shadow, _ = await asyncio.to_thread(backup_runtime.backup, host.data, target, observation=challenge)
            return shadow.name

        def observed(window):
            _require(not samples and len(copies) == 1)
            samples.append(window)

        status, finding = await voice_direct.observe(
            host.inventory, None, host.listen, voice_direct.connect_shadow, operations, host.coverage,
            archive=archive, held=fence, observed=observed)
        _require(status is machine.Readiness.COMPATIBLE and finding is Finding.EMPTY_OBSERVED)
        window, = samples
        third = window.third
        (normal, manifest), = copies
        request = _request(window, fence, fields, route, manifest)

        def boundary():
            _require(host.inventory() == state.receiver and _manifest(normal, fields) == manifest)
            persisted = inspect_round_readiness.inspect(host.data, app_root=host.app, snapshot=True)
            inspect_round_readiness.require_idle(persisted)
            _require(persisted.get('plan_memory_only_possible') is False
                     and persisted['plan_snapshot'] == fields['plan'])
            _require(operations().receiver == state.receiver and identity.installation() == root
                     and tuple(sorted(machine._policy().items())) == window.policy)
            latest = host.coverage(third.scope, third.challenge)
            _require(type(latest) is machine.Coverage and latest == third and latest.complete is True
                     and type(latest.humans) is int and latest.humans == 0
                     and latest.challenge is third.challenge)
            request.require_fresh()

        def seal():
            request.require_fresh()
            fence.seal(state.release)
            fence.require_sealed(state.release)
            boundary()
            fence.require_sealed(state.release)

        # No work is queued past the deadline. Reconcile even if sealing fails
        # partway through the persistent ledger / independent witness update.
        await asyncio.to_thread(boundary)
        sealing = True
        await asyncio.to_thread(seal)
        request.require_fresh()
        _require(host.submit(request) is True)
        return Outcome.SUBMITTED
    except Exception:
        return Outcome.UNCERTAIN if sealing else Outcome.STOPPED
