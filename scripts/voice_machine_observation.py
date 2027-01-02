"""Machine-only observation protocol. Dormant until a separately installed receiver.

The protected operations adapter supplies authoritative live readbacks. A result
is a diagnostic, never a release receipt or an alternative v2 confirmation.
"""
import asyncio
import hashlib
from dataclasses import dataclass, replace
from enum import Enum
import json
import os
import secrets
import time

from core.voice_probe_ipc import MANUAL_CONFIRM, MANUAL_FRESH, PAIR_WINDOW
from scripts import voice_observation_authority as auth
from scripts import voice_observation_identity as identity
from scripts import voice_observation_readback as readback
from scripts import voice_workload as workload
from scripts import voice_fence
from scripts.inspect_round_readiness import require_idle
from scripts.voice_cutover import REPLY_WINDOW
from scripts.voice_observation import Context, Finding, Restore
from scripts.voice_observation_authority import _require, _text, _SHA, _ID
from scripts.voice_observation_link import _stream, _read, _send

_PROTOCOL = 'con9sole.machine-observation.v1'
_STEPS = ('first', 'sampled', 'restored', 'final', 'sampled')
_FIELDS = ('target', 'running', 'active', 'machine', 'attempt', 'plan')


class Readiness(Enum):
    LEGACY = 'supervised_first_install_required'
    HOLD = 'missing_or_unverified_receiver'
    COMPATIBLE = 'observation_only'

    def __bool__(self):
        raise TypeError('Compatibility is not release authorization')


@dataclass(frozen=True)
class Receiver:
    running: str
    machine: str
    active: str
    protocol: str
    healthy: bool


def _policy():
    # Independently provisioned by the trusted controller. No PR/env defaults.
    raw = identity._public(identity._folder(False)/'workload-policy.json')
    value = json.loads(raw, object_pairs_hook=readback._unique)
    _require(set(value) == {'receiver', 'verifier', 'subject'})
    _text(_SHA, value['receiver'])
    _text(_SHA, value['verifier'])
    _text(r'[A-Za-z0-9_./:-]{1,256}', value['subject'])
    return value


def preflight(receiver):
    """Call with verified runtime inventory before allocating any release resources."""
    try:
        _require(type(receiver) is Receiver and receiver.healthy is True)
        _text(_SHA, receiver.running)
        _text(_SHA, receiver.active)
        _text('[a-f0-9]{1,32}', receiver.machine)
        if receiver.protocol == 'v2':
            return Readiness.LEGACY
        _require(receiver.protocol == _PROTOCOL and _policy()['receiver'] == receiver.running)
        return Readiness.COMPATIBLE
    except Exception:
        return Readiness.HOLD


async def observe(inventory, connect, operations, request_identity, coverage, *, archive=None, observed=None):
    """Protected host entry. Inventory comes from the running image, never the target."""
    try:
        async with asyncio.timeout(REPLY_WINDOW):
            receiver = await asyncio.to_thread(inventory)
            status = await asyncio.to_thread(preflight, receiver)
        if status is not Readiness.COMPATIBLE:
            return status, Finding.UNKNOWN
        async with asyncio.timeout(REPLY_WINDOW):
            sock = await connect()
        def bound():
            record = operations()
            _require(record.receiver == receiver)
            return record
        # _stream takes ownership, including when peer authentication fails.
        result = await control(sock, bound, request_identity, coverage, archive=archive, observed=observed)
        return status, result
    except Exception:
        return Readiness.HOLD, Finding.UNKNOWN


@dataclass(frozen=True)
class Evidence:
    # The controller obtains these independently of the job. Only digests of
    # separately verified, current pre-merge and pre-release observations.
    release: auth.Evidence
    receiver: Receiver
    premerge: str
    prerelease: str


@dataclass(frozen=True)
class Coverage:
    """Local readback of an independently verified source, never supplied by the job."""
    challenge: object
    scope: str
    receipt: str
    complete: bool
    humans: int


@dataclass(frozen=True)
class Window:
    began: float
    first: float
    restored: float
    sample: float
    third: Coverage
    last: float
    expires: float
    policy: tuple


def require_evidence(current):
    _require(type(current) is Evidence and type(current.release) is auth.Evidence
             and preflight(current.receiver) is Readiness.COMPATIBLE
             and current.premerge != current.prerelease and current.release.admin_session == '')
    for guard in ('scope_authorized', 'premerge_verified', 'prerelease_verified',
                  'run_current', 'policy_current', 'independent_coverage'):
        _require(current.release.gates[guard] is True)
    _text('[a-f0-9]{64}', current.premerge)
    _text('[a-f0-9]{64}', current.prerelease)


class _Session:
    def __init__(self, operations, channel, nonce):
        self.pid = os.getpid()
        self.started = time.monotonic()
        self.last = time.time()
        self.operations = operations
        self.policy = _policy()
        self.root = identity.installation()
        _require(channel == self.root.channel)
        self.nonce = _text(_ID, nonce)
        self.fields = self.snapshot()
        self.scope = json.dumps(self.fields, sort_keys=True, separators=(',', ':')).encode('ascii')
        self.file_id = None

    def snapshot(self):
        current = self.operations()
        require_evidence(current)
        fence = voice_fence.CURRENT.get()
        if fence is None:
            evidence = replace(current.release, lock=readback._held())
            fields = auth._common(evidence)
        else:
            _require(type(fence) is voice_fence.Fence)
            fields = fence.check(current.release)
            fields.update(fence_generation=fence.grant.generation, fence_epoch=fence.grant.epoch,
                          grant_id=fence.grant.approval)
        _require(self.policy == _policy() and self.root == identity.installation()
                 and (fields['running'], fields['machine'], fields['active']) ==
                     (current.receiver.running, current.receiver.machine, current.receiver.active))
        fields.update(purpose=_PROTOCOL, generation=self.root.generation, channel=self.root.channel,
                      approval=self.nonce, verifier=self.policy['verifier'], subject=self.policy['subject'],
                      issuer=identity._pin(self.root.public_key.encode('ascii')),
                      premerge=_text('[a-f0-9]{64}', current.premerge),
                      prerelease=_text('[a-f0-9]{64}', current.prerelease))
        return fields

    def recheck(self):
        if self.file_id is not None:
            auth._check_receipt(self.root, self.file_id, self.scope)
        _require(self.snapshot() == self.fields)
        now, elapsed = time.time(), time.monotonic() - self.started
        _require(self.pid == os.getpid() and 0 <= elapsed < PAIR_WINDOW and self.last <= now
                 and self.issued <= now < self.expires)
        self.last = now

    def admit(self, request_identity):
        _require(self.file_id is None)
        # A separately pinned job obtains the targeted assertion via a private adapter.
        # No assertions, grants or signing material go to the Bot.
        compact = request_identity(self.scope)
        self.issued, self.expires = workload.authenticate(compact, self.scope, self.fields)
        self.recheck()
        proof = identity._sign(self.root, self.scope, _PROTOCOL)
        auth._verify_signature(self.root.public_key, _PROTOCOL, self.scope, proof)
        self.recheck()
        _require(time.monotonic() < self.started + REPLY_WINDOW)
        self.file_id = auth._consume(self.root, self.scope)
        self.recheck()


def _correlation(fields, nonce, challenge):
    values = [_PROTOCOL, nonce, challenge, *(fields[k] for k in _FIELDS)]
    return hashlib.sha256(json.dumps(values, separators=(',', ':')).encode('ascii')).hexdigest()


async def control(sock, operations, request_identity, coverage, *, archive=None, observed=None):
    """No Admin interaction. Fail closed on stale or incomplete cross-process evidence."""
    try:
        async with _stream(sock, False) as (reader, writer, channel):
            async with asyncio.timeout(REPLY_WINDOW):
                kind, nonce = await _read(reader)
                _require(kind == _PROTOCOL)
                session = await asyncio.to_thread(_Session, operations, channel, nonce)
                await asyncio.to_thread(session.admit, request_identity)
            first = sample = time.monotonic()
            async with asyncio.timeout(PAIR_WINDOW):
                await _send(writer, _PROTOCOL, nonce, *(session.fields[k] for k in _FIELDS), session.expires)
                for index, stage in enumerate(_STEPS):
                    async with asyncio.timeout(PAIR_WINDOW if stage == 'restored' else REPLY_WINDOW):
                        frame = await _read(reader)
                        if frame == ['busy', nonce]:
                            return Finding.BUSY
                        _require(frame == [stage, nonce, str(index)])
                        await asyncio.to_thread(session.recheck)
                    now = time.monotonic()
                    if stage == 'restored':
                        # A fresh, independent third observation after verified backup.
                        # Pin its revision until the final reply. Never reuse a prior check.
                        restored = now
                        challenge = object()
                        scope = workload.audience(session.scope)
                        async with asyncio.timeout(REPLY_WINDOW):
                            third = await asyncio.to_thread(coverage, scope, challenge)
                            _require(type(third) is Coverage and third.challenge is challenge
                                     and third.scope == scope and third.complete is True
                                     and type(third.humans) is int and third.humans >= 0
                                     and _text('[a-f0-9]{64}', third.receipt) not in
                                         (session.fields['premerge'], session.fields['prerelease']))
                            if third.humans:
                                await _send(writer, 'busy', nonce)
                                return Finding.BUSY
                            await asyncio.to_thread(session.recheck)
                        sample = now = time.monotonic()
                        _require(restored <= now < restored + REPLY_WINDOW)
                    _require(sample <= now < sample + REPLY_WINDOW)
                    if stage == 'final':
                        _require(now < restored + MANUAL_CONFIRM)
                    await _send(writer, 'current', nonce, str(index))
                    if index == 1 and archive is not None:
                        async with asyncio.timeout(REPLY_WINDOW):
                            kind, echo, fresh = await _read(reader)
                            _require(kind == 'archive' and echo == nonce and _text(_ID, fresh))
                            await asyncio.to_thread(session.recheck)
                        # Read back the operator's independently gated backup. No
                        # default writer, fallback, retry or prune on this channel.
                        tag = _correlation(session.fields, nonce, fresh)
                        name = await archive(session.fields['target'], tag)
                        await asyncio.to_thread(session.recheck)
                        await _send(writer, 'archived', nonce, tag, name)
                async with asyncio.timeout(REPLY_WINDOW):
                    _require(await _read(reader) == ['empty_observed', nonce])
                    latest = await asyncio.to_thread(coverage, scope, challenge)
                    _require(type(latest) is Coverage and latest == third and latest.complete is True
                             and type(latest.humans) is int and latest.challenge is challenge)
                    await asyncio.to_thread(session.recheck)
                now = time.monotonic()
                _require(sample <= now < sample + REPLY_WINDOW and now < restored + MANUAL_FRESH
                         and now < first + PAIR_WINDOW)
                if observed is not None:
                    # Host-local evidence only. Never sent to the job or accepted
                    # as an approval. Preserve the original deadlines across ACK.
                    observed(Window(session.started, first, restored, sample, third,
                                    session.last, session.expires, tuple(sorted(session.policy.items()))))
                return Finding.EMPTY_OBSERVED
    except Exception:
        return Finding.UNKNOWN


async def receive(sock, monitor, runtime, inspect, backup, *, read_archive=None):
    """Bot-side operations use real Gateway revision semantics, no fabricated interactions."""
    try:
        async with _stream(sock, True) as (reader, writer, channel):
            nonce = secrets.token_hex(16)
            async with asyncio.timeout(REPLY_WINDOW):
                await _send(writer, _PROTOCOL, nonce)
                kind, echo, *values = await _read(reader)
                _require(kind == _PROTOCOL and echo == nonce)
                fields = dict(zip((*_FIELDS, 'expires'), values, strict=True))
            ctx = Context(*(fields[k] for k in ('target', 'running', 'machine', 'attempt')), object())
            _require(ctx.valid())
            expected = Receiver(ctx.running, ctx.machine, _text(_SHA, fields['active']), _PROTOCOL, True)
            plan = _text('[a-f0-9]{64}', fields['plan'])
            revision = monitor.current_revision()
            _require(type(revision) is int and revision >= 0)
            probe = monitor.bot._voice_probe
            wall = time.time()

            def check():
                nonlocal wall
                now = time.time()
                _require(type(fields['expires']) is int and wall <= now < fields['expires'] <= now + PAIR_WINDOW
                         and monitor.bot._voice_probe is probe and monitor.bot._voice_monitor is monitor
                         and (probe.running, probe.machine) == (ctx.running, ctx.machine)
                         and probe.closing is False and probe.sampling is False and probe.pair is None
                         and probe.manual is None and probe.confirmed is None
                         and monitor.current_revision() == revision)
                current = runtime()
                _require(type(current) is Receiver and current.healthy is True and current == expected)
                wall = now

            def read_inventory():
                # Disk I/O can release the event loop long enough for peer
                # trust to be withdrawn. Sample the binding after the read.
                state = inspect()
                _require(identity.pins(True)[0] == channel)
                return state

            async def inventory():
                check()
                state = await asyncio.to_thread(read_inventory)
                check()
                require_idle(state)
                _require(state.get('plan_memory_only_possible') is False and state['plan_snapshot'] == plan)

            async def boundary(index):
                check()
                await _send(writer, _STEPS[index], nonce, str(index))
                _require(await _read(reader) == ['current', nonce, str(index)])
                _require((await asyncio.to_thread(identity.pins, True))[0] == channel)
                check()

            async with asyncio.timeout(PAIR_WINDOW):
                for index in (0, 3):
                    async with asyncio.timeout(REPLY_WINDOW):
                        await boundary(index)
                        await inventory()
                        count = await monitor.read_count()
                        check()
                        _require(type(count) is int and count >= 0)
                        if count:
                            await _send(writer, 'busy', nonce)
                            return Finding.BUSY
                        await inventory()
                        await boundary(index + 1)
                        await inventory()
                    if index == 0:
                        challenge = object()
                        if read_archive is None:
                            receipt = await backup(ctx, challenge)
                        else:
                            _require(backup is None)
                            fresh = secrets.token_hex(16)
                            tag = _correlation(fields, nonce, fresh)
                            await _send(writer, 'archive', nonce, fresh)
                            kind, echo, digest, name = await _read(reader)
                            check()
                            _require(kind == 'archived' and echo == nonce and digest == tag)
                            receipt = await asyncio.to_thread(read_archive, ctx, challenge, tag, name)
                        check()
                        _require(type(receipt) is Restore and receipt.verified is True and receipt.context == ctx
                                 and receipt.challenge is challenge and receipt.snapshot == plan)
                        async with asyncio.timeout(MANUAL_CONFIRM):
                            await boundary(2)
                check()
                await _send(writer, 'empty_observed', nonce)
                return Finding.EMPTY_OBSERVED
    except Exception:
        return Finding.UNKNOWN
