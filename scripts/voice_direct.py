"""Dormant, observation-only Fly host entry. No TCP listener or deployment action."""
import asyncio
import base64
from pathlib import Path
import socket
import stat

from core.voice_probe_ipc import PAIR_WINDOW
from scripts import voice_direct_exec as bridge
from scripts import voice_fence
from scripts import voice_release_authority as authority
from scripts import voice_machine_observation as machine
from scripts import voice_observation_identity as identity
from scripts import voice_workload_link as link
from scripts.voice_cutover import REPLY_WINDOW
from scripts.voice_observation import Finding
from scripts.voice_observation_authority import _private, _require


async def connect_shadow():
    """Fixed local transport. Bot identity is checked separately by mutual TLS."""
    peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        peer.setblocking(False)
        await asyncio.get_running_loop().sock_connect(peer, str(identity._BOT / 'shadow.sock'))
        return peer
    except BaseException:
        peer.close()
        raise


async def _relay(listener, stream):
    # ClientHello, client Finished, OIDC assertion, final liveness echo.
    # No reconnect, multiplex, retry or resume. Fragmentation that cannot
    # complete a TLS flight within budget fails the whole observation.
    loop = asyncio.get_running_loop()
    stream.setblocking(False)
    with stream:
        for index in range(4):
            async with asyncio.timeout(PAIR_WINDOW if index == 2 else REPLY_WINDOW):
                peer, _ = await loop.sock_accept(listener)
                with peer:
                    peer.setblocking(False)
                    data = bytearray()
                    while len(data) <= bridge.LIMIT:
                        part = await loop.sock_recv(peer, bridge.LIMIT + 1 - len(data))
                        if not part:
                            break
                        data.extend(part)
                    await loop.sock_sendall(stream, bridge.unpack(data, index))
                    response = await loop.sock_recv(stream, bridge.LIMIT)
                    _require(response)
                    frame = str(index).encode() + b':' + base64.b64encode(response)
                    _require(len(frame) <= bridge.LIMIT)
                    await loop.sock_sendall(peer, frame)


async def observe(inventory, acquire, listen, connect, operations, coverage, *, archive=None,
                  held=None, observed=None):
    """Protected host injects a single authority, Bot IPC and independent observations.

    acquire opens the existing migrated authority for the exact verified grant.
    Only this host may claim it, after both independent checks. A failed attempt
    remains held until independent reconciliation. The job never owns it.
    """
    try:
        async with asyncio.timeout(REPLY_WINDOW):
            expected = await asyncio.to_thread(inventory)
            status = await asyncio.to_thread(machine.preflight, expected)
            if status is not machine.Readiness.COMPATIBLE:
                return status, Finding.UNKNOWN
            state = await asyncio.to_thread(operations)
            await asyncio.to_thread(machine.require_evidence, state)
            _require(state.receiver == expected)
            fields = voice_fence.intent(state.release)
            _require((fields['running'], fields['machine'], fields['active']) ==
                     (expected.running, expected.machine, expected.active))
            mandate = await asyncio.to_thread(authority.read, state)
            # A protected release controller can already own the exact claim.
            # Never reacquire it or fall back from a failed read to a new claim.
            _require((held is None) != (acquire is None))
            fence = held if held is not None else await asyncio.to_thread(acquire, mandate.grant)
            _require(type(fence) is voice_fence.Fence and fence.grant == mandate.grant)

            def checked():
                latest = operations()
                _require(latest == state and fence.grant == mandate.grant)
                mandate.check(latest)
                return latest

            await asyncio.to_thread(checked)
            _require(await asyncio.to_thread(inventory) == expected)
            await asyncio.to_thread(fence.check if held is not None else fence.claim, state.release)

        def current():
            receiver = inventory()
            _require(receiver == expected)
            return receiver

        def before_ack():
            current()
            latest = checked()
            mandate.live(latest)
            current()
            checked()
            fence.check(latest.release)

        token = voice_fence.CURRENT.set(fence)
        try:
            with listen() as listener:
                path = Path(bridge.ENDPOINT)
                _require(path.resolve(strict=True) == path and listener.family == socket.AF_UNIX
                         and listener.getsockname() == str(path) and not listener.getblocking())
                _private(path.parent, stat.S_ISDIR)
                _private(path, stat.S_ISSOCK)
                src, dst = socket.socketpair()
                with src, dst:
                    async with asyncio.TaskGroup() as tasks:
                        relay = tasks.create_task(_relay(listener, dst))
                        result = await link.observe_job(src, current, connect, checked, coverage,
                                                        before_ack=before_ack, archive=archive,
                                                        observed=observed)
                        if result[1] is not Finding.EMPTY_OBSERVED:
                            relay.cancel()
                return result
        finally:
            voice_fence.CURRENT.reset(token)
    except Exception:
        return machine.Readiness.HOLD, Finding.UNKNOWN
