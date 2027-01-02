"""On-demand, local-only voice observation. Never grants release authority."""
from __future__ import annotations

import asyncio
import errno
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import struct
import sys
from time import monotonic

_GUILD = 626378673523785731
_UID = 10001
_PATH = Path('/tmp/con9sole-voice-v1/probe.sock')
_PHASES = ('premerge', 'preflight', 'after-backup', 'compare')
_TIMEOUT = 5.0
_READ_TIMEOUT = 4.0
_LIMIT = 384
PAIR_WINDOW = 300  # seconds across backup, not the freshness bound for either sample
_MAX_ATTEMPTS = 4096
MANUAL_WAIT = 90  # human time only, never added to a live sample's five seconds
MANUAL_FRESH = 15
# Leave the full final runner budget for transport, validation and dispatch.
# The two monotonic clocks need not share an epoch.
MANUAL_CONFIRM = MANUAL_FRESH - int(_TIMEOUT)
_MANUAL_PREFIX = f'v2 {_GUILD} manual '.encode()


def manual_confirm_open(observed, now):
    # At the deadline, subtracting fractional timestamps can round below 10s.
    return observed <= now < observed + MANUAL_CONFIRM


def _sha(value):
    return re.fullmatch('[0-9a-f]{40}', value) and value != '0' * 40


def _check_runtime(running, machine, guild_id):
    if not (type(guild_id) is int and guild_id == _GUILD
            and _sha(running) and running == os.getenv('APP_COMMIT')
            and re.fullmatch('[0-9a-f]{1,32}', machine) and machine == os.getenv('FLY_MACHINE_ID')):
        raise ValueError('Unknown runtime')


def _peer_uid(writer):
    sock = writer.get_extra_info('socket')
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('iII'))
    return struct.unpack('iII', creds)[1]


def _private(info, kind):
    if not (kind(info.st_mode) and info.st_uid == _UID and not info.st_mode & 0o077):
        raise PermissionError('Unsafe probe path')


def _request(phase, candidate, running, machine, attempt, nonce):
    if not (phase in _PHASES and _sha(candidate)
            and re.fullmatch(r'[1-9][0-9]{0,18}(?:\.[1-9][0-9]{0,8})?', attempt)
            and re.fullmatch('[0-9a-f]{32}', nonce)):
        raise ValueError('Invalid observation context')
    return f'v1 {_GUILD} {phase} {candidate} {running} {machine} {attempt} {nonce}'.encode('ascii')


def pair_request(phase, candidate, running, machine, attempt, ticket, challenge):
    """Strict wire identity, shared with the runner. No v1 count-only fallback."""
    if (phase not in ('preflight', 'after-backup', 'manual') or not _sha(running)
            or not re.fullmatch('[0-9a-f]{1,32}', machine)
            or not re.fullmatch('[0-9a-f]{32}', ticket) or ticket == challenge):
        raise ValueError('Invalid observation pair')
    frame = _request('preflight' if phase == 'manual' else phase, candidate, running, machine, attempt, challenge)
    if phase == 'manual':  # never a v1 observation
        frame = frame.replace(b' preflight ', b' manual ', 1)
    return b'v2' + frame[2:] + b' ' + ticket.encode('ascii')


async def _frame(reader):
    # One bounded ASCII line per direction, explicitly terminated by EOF.
    line = await reader.readuntil()
    if await reader.read(1):
        raise ValueError('Unexpected trailing data')
    return line[:-1]


class _Manual:
    """Process-local, single-use challenge. Never holds an account or room list."""

    def __init__(self, key, first):
        self.candidate, self.attempt, _, self.revision = key
        self.first = first
        self.opened = monotonic()
        self.checking = False
        self.answer = asyncio.get_running_loop().create_future()

    def valid(self, current):
        now = monotonic()
        return (type(current) is int and current == self.revision
                and self.first <= now < self.first + PAIR_WINDOW
                and self.opened <= now < self.opened + MANUAL_WAIT)


class _Probe:
    def __init__(self, read_count, running, machine, revision=None, projection=None):
        self.read_count = read_count
        self.revision = revision
        self.projection = projection
        self.activation_events = None
        self.pair = None
        self._activation = None
        self._pending_activation = None
        self.manual = None
        self.confirmed = None
        self.attempts = set()
        self.sampling = False
        self.running = running
        self.machine = machine
        self.clients = set()
        self.closing = False
        self.bound = None
        self.lock = None

    def pending_manual(self):
        item = self.manual
        if (not self.closing and item is not None and not item.answer.done()
                and item.valid(self.revision())):
            return item
        return None

    def confirm_manual(self, item, observed):
        if (item is None or item is not self.pending_manual()
                or not item.opened <= observed
                or not manual_confirm_open(observed, monotonic())):
            return False
        item.answer.set_result(observed)
        return True

    def stage_feature(self, image, target):
        """Consume a supervised final observation once, before preparing a worker.

        This local veto cannot satisfy an IPC request or confirm a release.
        The closure is usable only in this process, in the same event loop.
        """
        receipt, self._activation = self._activation, None
        self._pending_activation = None
        if receipt is None:
            raise ValueError('missing final voice observation')
        key, first, observed, sampled = receipt
        candidate, attempt, _, revision = key

        def current():
            try:
                count = self.projection() if self.projection else None
                rev = self.revision()
            except Exception:
                return False
            now = monotonic()
            return (type(count) is int and count == 0 and not self.closing
                    and not self.sampling and self.running == image
                    and candidate == target and type(rev) is int and rev == revision
                    and first <= observed <= sampled <= now < first + PAIR_WINDOW
                    and now < sampled + _TIMEOUT and now < observed + MANUAL_FRESH)

        def note_veto(phase):
            # Already rejected. Diagnostics never run on the success path,
            # supply release evidence or expose the ticket or a member.
            try:
                if self.activation_events is not None:
                    joined, disconnected = self.activation_events(revision)
                    logging.getLogger(__name__).warning(
                        'Resident activation veto target=%s attempt=%s phase=%s joined=%s disconnected=%s',
                        candidate, attempt, phase, joined is True, disconnected is True)
            except Exception:
                pass

        if not current():
            if candidate == target and image == self.running:
                note_veto('preparation')
            raise ValueError('expired voice observation')
        token = self._pending_activation = object()

        def commit():
            if self._pending_activation is not token:
                raise ValueError('superseded voice observation')
            self._pending_activation = None
            if not current():
                note_veto('publication')
                raise ValueError('voice changed before activation')

        return commit

    async def sample(self, request):
        fields = request.decode('ascii').split(' ')
        if fields[0] == 'v1':
            _, _, phase, candidate, _, _, attempt, nonce = fields
            if request == _request(phase, candidate, self.running, self.machine, attempt, nonce):
                return await self.read_count()
            return None

        _, _, phase, candidate, _, _, attempt, challenge, ticket = fields
        if (self.revision is None or self.sampling or request != pair_request(
                phase, candidate, self.running, self.machine, attempt, ticket, challenge)):
            return None
        self._activation = self._pending_activation = None
        # A new runner directory is not proof of a new attempt. Keep every
        # preflight for this probe's lifetime, even across intervening runs.
        # Never evict an earlier attempt to make room for a new one.
        if phase == 'preflight':
            if attempt in self.attempts or len(self.attempts) >= _MAX_ATTEMPTS:
                return None
            self.attempts.add(attempt)
        # Single event loop. Consume the previous observation before any await.
        # Reconnects advance the revision, process replacement loses the pair.
        previous, self.pair = self.pair, None
        confirmed, self.confirmed = self.confirmed, None
        revision = self.revision()
        if type(revision) is not int or revision < 0:
            return None
        key = (candidate, attempt, ticket, revision)
        started = monotonic()
        if phase in ('manual', 'after-backup'):
            if (previous is None or previous[0] != key or challenge in previous[1]
                    or not 0 <= started - previous[2] < PAIR_WINDOW):
                return None
        self.sampling = True
        try:
            if phase == 'manual':
                if confirmed is not None:
                    return None
                self.manual = item = _Manual(key, previous[2])
                try:
                    async with asyncio.timeout(MANUAL_WAIT):
                        observed = await item.answer
                    if (observed is None or self.closing or not item.valid(self.revision())
                            or not manual_confirm_open(observed, monotonic())):
                        return None
                    self.pair = key, (*previous[1], challenge), previous[2]
                    self.confirmed = observed
                    return 0
                finally:
                    self.manual = None
            if phase == 'after-backup':
                if confirmed is None or not manual_confirm_open(confirmed, started):
                    return None
            count = await self.read_count()
            current = self.revision()
            if (type(current) is not int or current != revision or type(count) is not int
                    or not 0 <= monotonic() - started < _READ_TIMEOUT):
                return None
            if phase == 'preflight' and count == 0:
                self.pair = key, (challenge,), started
            elif phase == 'after-backup' and not 0 <= monotonic() - previous[2] < PAIR_WINDOW:
                return None
            if phase == 'after-backup' and confirmed is not None and not 0 <= monotonic() - confirmed < MANUAL_FRESH:
                return None
            if phase == 'after-backup' and type(count) is int and count == 0:
                self._activation = key, previous[2], confirmed, started
            return count
        finally:
            self.sampling = False

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.clients.add(task)
        try:
            async with asyncio.timeout(_TIMEOUT) as limit:
                if self.closing or _peer_uid(writer) not in (0, _UID):
                    return
                request = await _frame(reader)
                started = monotonic()
                window = _READ_TIMEOUT
                if request.startswith(_MANUAL_PREFIX):
                    window = MANUAL_WAIT
                    limit.reschedule(asyncio.get_running_loop().time() + window + 1)
                async with asyncio.timeout(window):
                    count = await self.sample(request)
                if self.closing or monotonic() - started >= window:
                    return
                if type(count) is int and count >= 0:
                    writer.write(request + b' ' + str(count).encode('ascii') + b'\n')
                    await writer.drain()
        except Exception:
            # Callback faults and invalid frames yield no evidence or diagnostics.
            pass
        finally:
            writer.close()
            self.clients.discard(task)

    async def close(self):
        if self.closing:
            return
        self.closing = True
        self.server.close()
        for task in self.clients:
            task.cancel()
        await asyncio.gather(*self.clients, return_exceptions=True)
        await self.server.wait_closed()
        self.cleanup()

    def cleanup(self):
        try:
            if self.bound is not None:
                current = _PATH.lstat()
                if stat.S_ISSOCK(current.st_mode) and os.path.samestat(self.bound, current):
                    _PATH.unlink()
        except FileNotFoundError:
            pass
        finally:
            os.close(self.lock)
            self.lock = None


async def start_probe(read_count, *, running: str, machine: str, guild_id: int, revision=None, projection=None):
    """Start in the bot loop. The caller must await close() on shutdown."""
    _check_runtime(running, machine, guild_id)
    if os.geteuid() != _UID or not hasattr(socket, 'SO_PEERCRED'):
        raise PermissionError('Unsupported probe identity')
    _PATH.parent.mkdir(mode=0o700, exist_ok=True)
    probe = _Probe(read_count, running, machine, revision, projection)
    # Keep the private directory locked until all users of this endpoint close.
    probe.lock = os.open(_PATH.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _private(os.fstat(probe.lock), stat.S_ISDIR)
        fcntl.flock(probe.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _remove_stale_socket()
        listener = socket.socket(socket.AF_UNIX)
        try:
            listener.bind(str(_PATH))
            probe.bound = _PATH.lstat()
            _PATH.chmod(0o600, follow_symlinks=False)
            probe.server = await asyncio.start_unix_server(probe.handle, sock=listener, limit=_LIMIT)
            return probe
        except BaseException:
            listener.close()
            raise
    except BaseException:
        probe.cleanup()
        raise


def _remove_stale_socket():
    try:
        previous = _PATH.lstat()
    except FileNotFoundError:
        return
    _private(previous, stat.S_ISSOCK)
    with socket.socket(socket.AF_UNIX) as check:
        check.setblocking(False)
        if check.connect_ex(str(_PATH)) != errno.ECONNREFUSED:
            raise OSError('Probe already in use')
    if not os.path.samestat(previous, _PATH.lstat()):
        raise OSError('Probe changed')
    _PATH.unlink()


async def _observe(phase, candidate, running, machine, attempt):
    _check_runtime(running, machine, _GUILD)
    request = _request(phase, candidate, running, machine, attempt, secrets.token_hex(16))
    return await _exchange(request)


async def _exchange(request):
    started = monotonic()
    _private(_PATH.parent.lstat(), stat.S_ISDIR)
    _private(_PATH.lstat(), stat.S_ISSOCK)
    timeout = MANUAL_WAIT + 2 if request.startswith(_MANUAL_PREFIX) else _TIMEOUT
    async with asyncio.timeout(timeout):
        reader, writer = await asyncio.open_unix_connection(str(_PATH), limit=_LIMIT)
        try:
            if _peer_uid(writer) != _UID:
                return None
            writer.write(request + b'\n')
            writer.write_eof()
            await writer.drain()
            echoed, count = (await _frame(reader)).rsplit(b' ', 1)
            if (echoed == request and re.fullmatch(rb'0|[1-9][0-9]{0,18}', count)
                    and monotonic() - started < timeout):
                return int(count)
        finally:
            writer.close()
    return None


def main(argv=None):
    count = None
    try:
        args = sys.argv[1:] if argv is None else argv
        if args[:1] == ['--pair']:
            request = pair_request(*args[1:])
            _check_runtime(args[3], args[4], _GUILD)
            observed = asyncio.run(_exchange(request))
            if observed is not None:
                print(request.decode('ascii'), observed)
                return 0  # A busy observation is also a successful read.
        names = ('--phase', '--candidate', '--running', '--machine', '--attempt')
        if len(args) == 2 * len(names) and set(args[::2]) == set(names):
            values = dict(zip(args[::2], args[1::2]))
            count = asyncio.run(_observe(*(values[name] for name in names)))
    except Exception:
        pass
    print(json.dumps({'covered': count is not None, 'humans': count}, separators=(',', ':')))
    return int(count is None)


if __name__ == '__main__':
    raise SystemExit(main())
