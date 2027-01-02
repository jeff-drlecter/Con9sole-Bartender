"""One observation over an already connected private byte stream. No listener."""
import asyncio
from contextlib import asynccontextmanager
import json
import secrets
import time

from core.voice_probe_ipc import MANUAL_FRESH, MANUAL_CONFIRM, PAIR_WINDOW
from scripts import voice_observation_identity as identity
from scripts.voice_observation_readback import Readback
from scripts.voice_cutover import REPLY_WINDOW
from scripts.voice_observation import Context, Finding
from scripts.voice_observation_authority import _ID, _require, _text

_LIMIT = 1536
_STAGES = ('first', 'ready', 'sampled', 'restored', 'report', 'reported', 'final', 'ready', 'sampled')
_BOUND = ('target', 'running', 'active', 'machine', 'attempt', 'admin_session', 'plan', 'expires')


@asynccontextmanager
async def _stream(sock, server):
    writer = transport = None
    try:
        async with asyncio.timeout(REPLY_WINDOW):
            ctx, channel, peer = await asyncio.to_thread(identity.transport, server)
            sock.setblocking(False)
            if server:
                reader = asyncio.StreamReader(limit=_LIMIT)
                protocol = asyncio.StreamReaderProtocol(reader)
                loop = asyncio.get_running_loop()
                transport, _ = await loop.connect_accepted_socket(
                    lambda: protocol, sock, ssl=ctx, ssl_handshake_timeout=REPLY_WINDOW)
                writer = asyncio.StreamWriter(transport, protocol, reader, loop)
            else:
                reader, writer = await asyncio.open_connection(
                    sock=sock, ssl=ctx, server_hostname=identity._SERVER, limit=_LIMIT,
                    ssl_handshake_timeout=REPLY_WINDOW)
            tls = writer.get_extra_info('ssl_object')
            await asyncio.to_thread(identity.authenticate, tls, channel, peer, server)
        yield reader, writer, channel
    finally:
        if writer is not None:
            writer.close()
        elif transport is not None:
            transport.abort()
        else:
            sock.close()


def _frame(values):
    return json.dumps(values, separators=(',', ':'), ensure_ascii=True, allow_nan=False).encode('ascii') + b'\n'


async def _send(writer, *values):
    data = _frame(values)
    _require(len(data) <= _LIMIT)
    writer.write(data)
    await writer.drain()


async def _read(reader):
    line = await reader.readuntil(b'\n')
    _require(len(line) <= _LIMIT)
    values = json.loads(line.decode('ascii'))
    _require(type(values) is list and line == _frame(values))
    return values


async def control(sock, operations):
    """Protected controller. No caller-selected keys, remote approvals or deploy action."""
    try:
        async with asyncio.timeout(PAIR_WINDOW):
            async with _stream(sock, False) as (reader, writer, channel):
                async with asyncio.timeout(REPLY_WINDOW):
                    # Verify the peer has also completed client authentication.
                    hello, nonce = await _read(reader)
                    _require(hello == 'hello')
                    _text(_ID, nonce)
                    admission, fields = await asyncio.to_thread(identity.admit, Readback(operations), channel)
                    # Charge the whole exchange on this clock, starting before
                    # the frame that first allows the peer to begin a reading.
                    sample = time.monotonic()
                    await _send(writer, 'observe', nonce, *(fields[k] for k in _BOUND))
                report = None
                for index, stage in enumerate(_STAGES):
                    wait = {'restored': PAIR_WINDOW, 'reported': MANUAL_CONFIRM}.get(stage, REPLY_WINDOW)
                    async with asyncio.timeout(wait):
                        message = await _read(reader)
                    if message == ['busy', nonce]:
                        return Finding.BUSY
                    _require(message == [stage, nonce, str(index)])
                    _require(await asyncio.to_thread(admission.recheck) == fields)
                    now = time.monotonic()
                    if stage == 'report':
                        report = now
                    if stage in ('reported', 'final'):
                        _require(report <= now < report + MANUAL_CONFIRM)
                    if stage == 'reported':
                        sample = now  # before 'current' permits the final read
                    if stage in ('first', 'final', 'ready', 'sampled'):
                        _require(sample <= now < sample + REPLY_WINDOW)
                    await _send(writer, 'current', nonce, str(index))
                async with asyncio.timeout(REPLY_WINDOW):
                    result, echo = await _read(reader)
                _require(echo == nonce and result in ('empty_observed', 'busy'))
                _require(await asyncio.to_thread(admission.recheck) == fields)
                now = time.monotonic()
                _require(sample <= now < sample + REPLY_WINDOW and report <= now < report + MANUAL_FRESH)
                return Finding(result)
    except Exception:
        return Finding.UNKNOWN


async def receive(sock, observer, local_session, monitor, cog, inter, inspect, backup, report):
    """Bot side. Match the *local* authenticated Admin session and active version."""
    try:
        async with asyncio.timeout(PAIR_WINDOW):
            async with _stream(sock, True) as (reader, writer, channel):
                nonce = secrets.token_hex(16)
                async with asyncio.timeout(REPLY_WINDOW):
                    await _send(writer, 'hello', nonce)
                    verb, echo, *values = await _read(reader)
                    _require(verb == 'observe' and echo == nonce)
                    bound = dict(zip(_BOUND, values, strict=True))
                context = Context(bound['target'], bound['running'], bound['machine'], bound['attempt'], object())
                _text(_ID, bound['admin_session'])
                _text('[0-9a-f]{40}', bound['active'])
                _text('[0-9a-f]{64}', bound['plan'])
                admin, session, active = local_session()
                _require(admin is not None and session == bound['admin_session'] and active == bound['active'])
                sequence = iter(enumerate(_STAGES))
                last = time.time()

                def fresh():
                    nonlocal last
                    now = time.time()
                    _require(type(bound['expires']) is int and last <= now < bound['expires'] <= now + PAIR_WINDOW)
                    last = now

                def current():
                    member, token, revision = local_session()
                    _require(member is admin and token == session and revision == active)
                    return context

                def persisted():
                    result = inspect()
                    _require(result['plan_snapshot'] == bound['plan'])
                    return result

                async def checkpoint(stage):
                    index, expected = next(sequence)
                    _require(stage == expected)
                    fresh()
                    async with asyncio.timeout(REPLY_WINDOW):
                        await _send(writer, stage, nonce, str(index))
                        _require(await _read(reader) == ['current', nonce, str(index)])
                        _require((await asyncio.to_thread(identity.pins, True))[0] == channel)

                result = await observer._sample(context, current, monitor, cog, inter, persisted, backup, report,
                                                admin=admin, fresh=fresh, checkpoint=checkpoint)
                if result is Finding.EMPTY_OBSERVED:
                    _require(next(sequence, None) is None)
                    fresh()
                if result is not Finding.UNKNOWN:
                    await _send(writer, result.value, nonce)
                return result
    except Exception:
        return Finding.UNKNOWN
