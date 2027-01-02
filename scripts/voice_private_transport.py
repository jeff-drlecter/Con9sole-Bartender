"""Single-session adapters for already authorised, socket-activated private links.

This module never opens a listener, resolves a host, configures a network or
changes a runtime. The host hands off an exclusive nonblocking listener.
"""
import asyncio
from dataclasses import dataclass
import ipaddress
import json
import socket

from scripts import voice_machine_observation as machine
from scripts import voice_observation_identity as identity
from scripts import voice_workload_link as link
from scripts.voice_cutover import REPLY_WINDOW
from scripts.voice_observation import Finding
from scripts.voice_observation_authority import _require, _text
from scripts.voice_observation_readback import _unique

_JOB_PORT = 443


@dataclass(frozen=True)
class Route:
    machine: str
    source: str
    receiver: str
    port: int
    ingress: str = ''
    runner: str = ''


def _load(server):
    # The Bot receives no runner information. Both hosts independently pin
    # one machine and both IPv6 endpoints. No candidate, DNS or job input.
    raw = identity._public(identity._folder(server) / 'private-route.json')
    config = json.loads(raw, object_pairs_hook=_unique)
    fields = {'machine', 'source', 'receiver', 'port'}
    if not server:
        fields.update(('ingress', 'runner'))
    _require(type(config) is dict and set(config) == fields)
    route = Route(**config)
    _text('[a-f0-9]{1,32}', route.machine)
    _require(type(route.port) is int and 1024 <= route.port <= 65535)
    _require(route.source != route.receiver)
    for value in (route.source, route.receiver):
        ip = ipaddress.IPv6Address(value)
        _require(str(ip) == value and ip.scope_id is None and ip in ipaddress.ip_network('fdaa::/16'))
    if not server:
        _require(route.runner != route.ingress)
        for value in (route.runner, route.ingress):
            link.private_address(value)
    return route


def _bound(route, server, runtime):
    current = runtime()
    _require(type(current) is machine.Receiver and current.healthy is True
             and current.protocol == machine._PROTOCOL and current.machine == route.machine
             and route == _load(server))
    return current


async def _accept(listener, family, address, port, peer):
    # macOS exposes SO_ACCEPTCONN but does not reliably implement getsockopt
    # for it. Require a successful OS accept on the exact socket instead.
    _require(listener.family == family and listener.type == socket.SOCK_STREAM
             and not listener.getblocking()
             and listener.getsockname()[:2] == (address, port))
    conn, remote = await asyncio.get_running_loop().sock_accept(listener)
    listener.close()
    try:
        _require(remote[0] == peer and conn.getsockname()[:2] == (address, port))
        return conn
    except BaseException:
        conn.close()
        raise


async def _connect(route):
    sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    try:
        sock.setblocking(False)
        sock.bind((route.source, 0))
        target = (route.receiver, route.port)
        await asyncio.get_running_loop().sock_connect(sock, target)
        _require(sock.getsockname()[0] == route.source and sock.getpeername()[:2] == target)
        return sock
    except BaseException:
        sock.close()
        raise


async def controller(listener, inventory, operations, coverage):
    """Consume one job connection. Never connect to a legacy Bot or retry."""
    try:
        with listener:
            async with asyncio.timeout(REPLY_WINDOW):
                expected = await asyncio.to_thread(inventory)
                status = await asyncio.to_thread(machine.preflight, expected)
                if status is not machine.Readiness.COMPATIBLE:
                    return status, Finding.UNKNOWN
                route = await asyncio.to_thread(_load, False)

                def current():
                    value = _bound(route, False, inventory)
                    _require(value == expected)
                    return value

                def readback():
                    record = operations()
                    current()
                    return record

                async def connect():
                    await asyncio.to_thread(current)
                    return await _connect(route)

                await asyncio.to_thread(current)
                conn = await _accept(listener, socket.AF_INET, route.ingress, _JOB_PORT, route.runner)
            return await link.observe_job(conn, current, connect, readback, coverage)
    except Exception:
        return machine.Readiness.HOLD, Finding.UNKNOWN


async def receiver(listener, monitor, runtime, inspect, backup):
    """Bot endpoint. Disk policy reads stay outside the Gateway loop."""
    try:
        with listener:
            async with asyncio.timeout(REPLY_WINDOW):
                route = await asyncio.to_thread(_load, True)
                expected = runtime()
                await asyncio.to_thread(_bound, route, True, lambda: expected)
                conn = await _accept(listener, socket.AF_INET6, route.receiver, route.port, route.source)

            def checked_inventory():
                result = inspect()
                _require(_load(True) == route)
                return result

            def current():
                value = runtime()
                _require(value == expected)
                return value

            return await machine.receive(conn, monitor, current, checked_inventory, backup)
    except Exception:
        return Finding.UNKNOWN
