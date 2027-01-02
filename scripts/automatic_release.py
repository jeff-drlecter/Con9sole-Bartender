"""Protected-host handoff for a separately authorised ordinary release.

No CLI, default submitter, deployment credential or change to the active
workflow. The host owns every adapter. Neither the Actions caller nor the
observer can supply a target, sign a release or acknowledge the v2 waiter.
"""
import asyncio
from dataclasses import asdict, dataclass
from enum import Enum
import fcntl
import hashlib
import json
import os
import secrets
import stat
import subprocess
import tempfile
from pathlib import Path
import time

from core.voice_probe_ipc import MANUAL_CONFIRM, MANUAL_FRESH, PAIR_WINDOW
from scripts import backup_runtime, inspect_round_readiness, release_admission, release_control, resident_release
from scripts import release_machine, voice_direct, voice_fence, voice_machine_observation as machine
from scripts import voice_observation_identity as identity, voice_observation_readback as readback
from scripts import voice_release_authority as authority
from scripts.voice_cutover import REPLY_WINDOW
from scripts.voice_observation import Finding
from scripts.voice_observation_authority import _private, _require, _text, _verify_signature

_PURPOSE = 'con9sole.release.automatic.v1'
_TRANSFER = 'con9sole.release.automatic.lock.v1'


class Outcome(Enum):
    STOPPED = 'no submission'
    UNCERTAIN = 'reconcile before any further action'
    SUBMITTED = 'verify deployment and health separately'

    def __bool__(self):
        raise TypeError('Handoff is not deployment evidence')


def _manifest(folder, fields, tag, *, written=None):
    """Only the current verified session may adopt this exact archive."""
    marker = folder / 'manifest.json'
    _require(folder.resolve(strict=True) == folder and not marker.is_symlink())
    _private(folder, stat.S_ISDIR)
    _private(marker, stat.S_ISREG)
    raw = marker.read_bytes()
    data = json.loads(raw, object_pairs_hook=readback._unique)
    _require(data['target_sha'] == fields['target'] and data['ready'] is True
             and data['pruned_backups'] == 0 and data['observation'] == _text('[a-f0-9]{64}', tag))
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
class Archive:
    folder: Path
    tag: str
    digest: str
    parent_id: tuple
    folder_id: tuple

    def retain(self, data, fields):
        """Rename once on the same filesystem, under the writer's own lock.

        Only after the receiver independently verified this challenge. Never
        adopt a previous comparison, overwrite a release or copy live stores.
        A partial handoff or crash must be reconciled, never guessed.
        """
        root = data / 'release_backups'
        stage = root / backup_runtime.OBSERVATION_DIR
        source = self.folder
        dest = root / source.name
        _require(source.parent == stage and backup_runtime.BACKUP_NAME.fullmatch(source.name)
                 and source.resolve(strict=True) == source and not stage.is_mount())
        fd = os.open(data, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _private(root, stat.S_ISDIR)
            _require(_private(stage, stat.S_ISDIR) == self.parent_id
                     and list(stage.iterdir()) == [source] and not os.path.lexists(dest)
                     and _private(source, stat.S_ISDIR) == self.folder_id
                     and _manifest(source, fields, self.tag) == self.digest)
            _require(not os.path.lexists(dest) and _private(source, stat.S_ISDIR) == self.folder_id)
            source.rename(dest)
            _require(_private(dest, stat.S_ISDIR) == self.folder_id
                     and _private(stage, stat.S_ISDIR) == self.parent_id)
            stage.rmdir()  # Only our own, now empty staging directory.
            parent = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
            return dest
        finally:
            os.close(fd)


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
    previous: str
    previous_active: str
    previous_image: str
    volume: str

    def verify_previous(self, machines, receiver):
        """Check the pinned prior pair and volume. Never a rollback approval."""
        actual = release_machine.validate(machines)
        _require(actual == dict(machine=self.machine, rollback_image=self.previous_image,
                                persistent_volume=self.volume)
                 and type(receiver) is machine.Receiver and receiver.healthy is True
                 and (receiver.machine, receiver.running, receiver.active)
                 == (self.machine, self.previous, self.previous_active))

    def require_fresh(self):
        """Also called by the protected adapter immediately at the send."""
        _require(self.checked_wall <= time.time() < self.expires
                 and self.checked_mono <= time.monotonic() < self.deadline)


def _approval():
    folder = identity._folder(False)
    return (release_control._enrollment(), readback._read(folder/'automatic-release.json', 8192),
            readback._read(folder/'automatic-release.sig', 1024))


def _policy(state, grant, observation, route, before, enabled, volume):
    return release_control._raw(dict(
        purpose=_PURPOSE, grant=asdict(grant), release=voice_fence.intent(state.release),
        observation=hashlib.sha256(observation).hexdigest(), route=route, before=before,
        volume=_text('[A-Za-z0-9_-]{1,96}', volume), enabled=enabled,
        premerge=state.premerge, prerelease=state.prerelease))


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
                            env['RESIDENT_BEFORE'], env['RESIDENT_ENABLED'], env['PERSISTENT_VOLUME']))
    return fields


def _deadline(window):
    _require(window.began <= window.first <= window.restored <= window.sample
             < window.restored + REPLY_WINDOW)
    return min(window.began + PAIR_WINDOW, window.restored + MANUAL_CONFIRM,
               window.restored + MANUAL_FRESH, window.sample + REPLY_WINDOW)


def _request(window, fence, fields, route, manifest, volume):
    # Sample monotonic first. Time spent reading either clock cannot extend
    # the absolute OIDC expiry or the lifetime of the independent grant.
    mono, wall = time.monotonic(), time.time()
    expires = min(window.expires, fence.grant.expires)
    _require(window.last <= wall < expires and window.sample <= mono)
    deadline = min(_deadline(window), mono + (expires - wall),
                   fence.start + (fence.grant.expires - fence.created))
    _require(mono < deadline)
    return Request(fields['target'], fields['machine'], fields['attempt'], route,
                   manifest, fields['plan'], deadline, expires, wall, mono,
                   fields['running'], fields['active'], fields['image'], volume)


def _held(raw, witness):
    # Re-open only the pre-existing migrated ledger, never a caller-selected
    # database or a cached claim. Fence opens mode=ro/rw, never creates.
    grant = voice_fence.Grant(**release_control._parse(raw)['grant'])
    return voice_fence.Fence(identity._folder(False) / 'authority.db', grant, witness)


def _agent(trust):
    """The protected host is provisioned out of band. Never use the user's agent."""
    root = identity._folder(False)
    path = root / 'lock-attestor.sock'
    pin = _private(path, stat.S_ISSOCK)
    _require(pin != _private(root / 'signer.sock', stat.S_ISSOCK))
    env = {'SSH_AUTH_SOCK': str(path), 'SSH_ASKPASS_REQUIRE': 'never', 'LC_ALL': 'C'}
    keys = subprocess.run(['/usr/bin/ssh-add', '-L'], env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=1,
                          start_new_session=True, check=True).stdout.decode('ascii').splitlines()
    _require(len(keys) == 1 and ' '.join(keys[0].split()[:2]) == trust.controller
             and _private(path, stat.S_ISSOCK) == pin)
    return pin, env


def _attest(host, env, nonce, snapshot, agent_pin):
    """Reconstruct the receipt locally. No job-supplied signing bytes or key path."""
    material = _approval()
    trust, raw, signature = material
    trust.validate()
    _verify_signature(trust.issuer, _PURPOSE, raw, signature)
    observation = authority._material()
    _require(len({trust.controller, trust.issuer, identity.installation().public_key, observation[0]}) == 4)
    _verify_signature(observation[0], authority._PURPOSE, observation[1], observation[2])
    fence = _held(raw, host.witness)

    def read():
        state = host.operations()
        fields = _current(state, fence, env, material, observation)
        if snapshot is None:
            fence.check(state.release)
        else:
            fence.require_sealed(state.release)
        with fence._transaction() as db:
            live = fence._check(db)
        _require(live.epoch == fence.grant.epoch and
                 live.phase == ('held' if snapshot is None else 'uncertain'))
        return fields, live

    fields, live = read()
    manifest = None
    if snapshot is not None:
        _require(type(snapshot) is Archive and backup_runtime.BACKUP_NAME.fullmatch(snapshot.folder.name))
        retained = host.data / 'release_backups' / snapshot.folder.name
        _require(_private(retained, stat.S_ISDIR) == snapshot.folder_id)
        manifest = _manifest(retained, fields, snapshot.tag)
        _require(manifest == snapshot.digest)
    payload = transfer_payload(nonce, live, raw, manifest)
    current_pin, clean = _agent(trust)
    _require(current_pin == agent_pin and read() == (fields, live))
    with tempfile.TemporaryDirectory(dir=identity._folder(False)) as directory:
        public = Path(directory) / 'controller.pub'
        public.write_text(trust.controller + '\n', encoding='ascii')
        proof = subprocess.run(['/usr/bin/ssh-keygen', '-Y', 'sign', '-f', str(public), '-n', _TRANSFER],
                               input=payload, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               env=clean, start_new_session=True, check=True, timeout=2).stdout
    _require(_agent(trust)[0] == agent_pin and read() == (fields, live))
    return proof


def _receipt(host, env, fence, release, material, agent_pin, *, snapshot=None):
    """Verify the independent controller read against this handoff's own state."""
    trust, raw, _ = material
    start = time.monotonic()
    manifest = None if snapshot is None else snapshot.digest
    phase = 'held' if manifest is None else 'uncertain'
    nonce = secrets.token_hex(16)

    def verify():
        if manifest is None:
            fence.check(release)
        else:
            fence.require_sealed(release)
        with fence._transaction() as db:
            live = fence._check(db)
        _require(live.phase == phase and live.epoch == fence.grant.epoch
                 and live.generation == trust.generation and _approval() == material)
        return live

    current = verify()
    proof = _attest(host, env, nonce, snapshot, agent_pin)
    payload = transfer_payload(nonce, current, raw, manifest)
    _verify_signature(trust.controller, _TRANSFER, payload, proof)
    _require(verify() == current and start <= time.monotonic() < start + REPLY_WINDOW)


def transfer_payload(nonce, current, policy, manifest):
    _text('[a-f0-9]{32}', nonce)
    _require(type(current) is voice_fence.Witness and current.sole_authority is True)
    if manifest is not None:
        _text('[a-f0-9]{64}', manifest)
    return release_control._raw(dict(nonce=nonce, witness=asdict(current),
                                     policy=hashlib.sha256(policy).hexdigest(), manifest=manifest))


async def handoff(host, env, *, dispatch):
    """One protected controller call. A lost submit reply is never retried.

    The trusted host pins the data root. The job cannot supply paths.
    coverage() must track the same challenge and invalidate on *any* intervening voice/scope change.
    dispatch() must call request.require_fresh() after its last live readback
    immediately before the synchronous single send. Never enqueue.
    """
    sealing = False
    try:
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
            fence = await asyncio.to_thread(_held, raw, host.witness)
            state = await asyncio.to_thread(host.operations)
            fields = await asyncio.to_thread(_current, state, fence, env, material, observation)
            volume = env['PERSISTENT_VOLUME']
            before = await asyncio.to_thread(host.machines)
            _require(release_machine.validate(before) == dict(machine=fields['machine'],
                     persistent_volume=volume, rollback_image=fields['image']))
            agent_pin, _ = await asyncio.to_thread(_agent, trust)
            await asyncio.to_thread(_receipt, host, env, fence, state.release, material, agent_pin)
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
            folder, written = await asyncio.to_thread(
                backup_runtime.backup, host.data, target, observation=challenge)
            digest = await asyncio.to_thread(_manifest, folder, fields, challenge, written=written)
            copies.append(Archive(folder, challenge, digest, _private(folder.parent, stat.S_ISDIR),
                                  _private(folder, stat.S_ISDIR)))
            await asyncio.to_thread(operations)
            await asyncio.to_thread(fence.check, state.release)
            return folder.name

        def observed(window):
            _require(not samples and len(copies) == 1)
            samples.append(window)

        status, finding = await voice_direct.observe(
            host.inventory, None, host.listen, voice_direct.connect_shadow, operations, host.coverage,
            archive=archive, held=fence, observed=observed)
        _require(status is machine.Readiness.COMPATIBLE and finding is Finding.EMPTY_OBSERVED)
        window, = samples
        third = window.third
        snapshot, = copies
        request = _request(window, fence, fields, route, snapshot.digest, volume)

        def boundary():
            receiver = host.inventory()
            _require(receiver == state.receiver)
            request.verify_previous(host.machines(), receiver)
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

        def retain():
            _require(_agent(trust)[0] == agent_pin)
            boundary()
            fence.check(state.release)
            return snapshot.retain(host.data, fields)

        def seal():
            request.require_fresh()
            fence.seal(state.release)
            _receipt(host, env, fence, state.release, material, agent_pin, snapshot=snapshot)
            _require(_private(normal, stat.S_ISDIR) == snapshot.folder_id
                     and _manifest(normal, fields, snapshot.tag) == snapshot.digest)
            boundary()
            fence.require_sealed(state.release)
            _require(_agent(trust)[0] == agent_pin)

        # No work is queued past the deadline. Reconcile even if sealing fails
        # partway through the persistent ledger / independent witness update.
        normal = await asyncio.to_thread(retain)
        sealing = True
        await asyncio.to_thread(seal)
        request.require_fresh()
        def final():
            _require(_private(normal, stat.S_ISDIR) == snapshot.folder_id
                     and _manifest(normal, fields, snapshot.tag) == snapshot.digest)
            fence.require_sealed(state.release)
            _require(_agent(trust)[0] == agent_pin)
            boundary()

        _require(dispatch(request, material, fence, state.release, final) is True)
        return Outcome.SUBMITTED
    except Exception:
        return Outcome.UNCERTAIN if sealing else Outcome.STOPPED
