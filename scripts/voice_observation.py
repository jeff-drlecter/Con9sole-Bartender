"""Dormant private voice observation. No cutover authority or manual IPC."""
import asyncio
from dataclasses import dataclass
from enum import Enum
from math import isfinite
import re
from time import monotonic

from cogs.community_levels import _voice_rooms
from core.voice_probe_ipc import MANUAL_CONFIRM, MANUAL_FRESH, PAIR_WINDOW
from features.voice_confirmation import _eligible
from scripts.inspect_round_readiness import require_idle
from scripts.voice_cutover import REPLY_WINDOW
from scripts.voice_observation_authority import Admission


class Finding(Enum):
    EMPTY_OBSERVED = 'empty_observed'
    BUSY = 'busy'
    UNKNOWN = 'unknown'

    def __bool__(self):
        raise TypeError('Observations are not permissions')


@dataclass(frozen=True)
class Context:
    target: str
    running: str
    machine: str
    attempt: str
    owner: object  # local handle for the verified claim, never a credential

    def valid(self):
        return bool(type(self.owner) is object and self.target != self.running
                and all(type(v) is str and v != '0'*40 and re.fullmatch('[0-9a-f]{40}', v)
                        for v in (self.target, self.running))
                and type(self.machine) is str and re.fullmatch('[0-9a-f]{1,32}', self.machine)
                and type(self.attempt) is str
                and re.fullmatch(r'[1-9][0-9]{0,18}\.[1-9][0-9]{0,8}', self.attempt))


@dataclass(frozen=True)
class Restore:
    context: Context
    challenge: object
    snapshot: str
    verified: bool


class _Busy(Exception):
    pass


def _require(ok):
    if not ok:
        raise ValueError('Incomplete observation')


class Observer:
    """One observer per receiver lifetime. Never touches the v2 pair."""

    def __init__(self, clock=monotonic):
        self.clock = clock
        self._seen = set()
        self._active = False

    async def observe(self, permit, readback, monitor, cog, inter, inspect, backup, report, *, admin):
        """Trusted adapters only. Resolve the admin session independently of the permit."""
        if self._active:
            return Finding.UNKNOWN
        def resolve():
            # Resolve the signed session from the controller's current approval,
            # independently of the member presenting the interaction.
            approved_admin, evidence = readback()
            _require(approved_admin is admin and admin is not None)
            return evidence

        admission = Admission(permit, resolve)
        try:
            self._active = True
            async with asyncio.timeout(REPLY_WINDOW):
                bound = await asyncio.to_thread(admission.begin)
            context = Context(bound['target'], bound['running'], bound['machine'], bound['attempt'], object())

            def current():
                admission.recheck()
                return context

            def persisted():
                result = inspect()
                _require(result['plan_snapshot'] == bound['plan'])
                return result
        except Exception:
            return Finding.UNKNOWN
        finally:
            self._active = False
        return await self._sample(context, current, monitor, cog, inter, persisted, backup, report,
                                  admin=admin, fresh=admission.ensure_fresh)

    async def _sample(self, expected, current, monitor, cog, inter, inspect, backup, report, *, admin, fresh,
                      checkpoint=None):
        if (type(expected) is not Context or not expected.valid()
                or expected.attempt in self._seen or len(self._seen) >= 4096):
            return Finding.UNKNOWN
        self._seen.add(expected.attempt)
        if self._active:
            return Finding.UNKNOWN
        self._active = True
        try:
            async with asyncio.timeout(PAIR_WINDOW):
                return await self._observe(expected, current, monitor, cog, inter, inspect, backup, report,
                                           admin, fresh, checkpoint)
        except _Busy:
            return Finding.BUSY
        except Exception:
            return Finding.UNKNOWN
        finally:
            self._active = False

    async def _observe(self, expected, current, monitor, cog, inter, inspect, backup, report, admin, fresh,
                       checkpoint):
        first = last = self.clock()
        revision = monitor.current_revision()
        probe = cog.bot._voice_probe
        guild, actor = inter.guild, inter.user.id
        _require(type(revision) is int and revision >= 0 and type(actor) is int and actor > 0)

        def tick():
            nonlocal last
            stamp = self.clock()
            _require(type(first) in (float, int) and type(stamp) in (float, int)
                     and isfinite(stamp) and 0 <= first <= last <= stamp < first + PAIR_WINDOW)
            last = stamp
            return stamp

        async def boundary(stage):
            tick()
            if checkpoint is not None:
                await checkpoint(stage)
            actual = current()
            _require(type(actual) is Context and actual.valid() and actual == expected)
            _require(cog.bot is monitor.bot and cog.bot._voice_monitor is monitor
                     and cog.bot._voice_probe is probe and probe.closing is False
                     and (probe.running, probe.machine) == (expected.running, expected.machine)
                     and probe.pair is None and probe.manual is None and probe.confirmed is None
                     and probe.sampling is False
                     and guild is monitor.baseline is inter.guild and guild.id == monitor.guild_id
                     and guild.get_member(actor) is admin
                     and type(inter.user.id) is int and inter.user.id == actor
                     and inter.guild_id == guild.id and _eligible(cog, inter))
            rev = monitor.current_revision()
            _require(type(rev) is int and rev == revision)
            rooms = _voice_rooms(guild, guild.get_member(actor))
            _require(type(rooms) is list)
            if rooms:
                raise _Busy
            fresh()
            return tick()

        def fingerprint():
            state = inspect()
            require_idle(state)  # deliberately hold even recoverable active plans
            _require(state.get('plan_memory_only_possible') is False)
            digest = state['plan_snapshot']
            _require(type(digest) is str and re.fullmatch('[0-9a-f]{64}', digest))
            return digest

        async def read(report_time=None):
            start = tick()
            async with asyncio.timeout(REPLY_WINDOW):
                await boundary('first' if report_time is None else 'final')
                digest = fingerprint()
                ready = await boundary('ready')
                _require(ready < start + REPLY_WINDOW)
                if report_time is not None:
                    _require(ready < report_time + MANUAL_CONFIRM)
                count = await monitor.read_count()
                _require(fingerprint() == digest)
                finished = await boundary('sampled')
                if checkpoint is not None:
                    # A remote recheck yields the loop. Do not reuse the
                    # pre-await ledger or timestamp after that round trip.
                    _require(fingerprint() == digest)
                    _require(monitor.current_revision() == revision)
                    fresh()
                    finished = tick()
                _require(finished < start + REPLY_WINDOW)
                if report_time is not None:
                    _require(finished < report_time + MANUAL_FRESH)
                _require(type(count) is int and count >= 0)
                if count:
                    raise _Busy
                return digest

        original = await read()
        challenge = object()
        receipt = await backup(expected, challenge)
        await boundary('restored')
        _require(type(receipt) is Restore and type(receipt.context) is Context
                 and receipt.context.valid() and receipt.context == expected
                 and receipt.challenge is challenge and receipt.verified is True
                 and type(receipt.snapshot) is str and receipt.snapshot == original)

        # Observe page one of the private command, without accepting a click,
        # parsing UI text or injecting a manual result into the release probe.
        observed = await boundary('report')
        report_challenge = object()
        async with asyncio.timeout(MANUAL_CONFIRM):
            _require(await report(cog, inter, report_challenge) is report_challenge)
        _require(await boundary('reported') < observed + MANUAL_CONFIRM)
        _require(await read(observed) == original)
        return Finding.EMPTY_OBSERVED
