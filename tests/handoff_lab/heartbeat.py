"""Real discord.py heartbeat and parser on one local WebSocket. No login."""
import asyncio
import json
import socket
import time
from contextlib import asynccontextmanager

from aiohttp import ClientSession, web
from discord.gateway import DiscordWebSocket

from limits import require

INTERVAL_MS = 50
GAP_LIMIT_MS = 250


class Peer:
    def __init__(self):
        self.socket = None
        self.arrivals = []
        self.acks = []
        self.suppress = False
        self.last_sequence = None
        self.valid = True

    async def accept(self, request):
        require(self.socket is None, 'unexpected reconnect')
        self.socket = web.WebSocketResponse()
        await self.socket.prepare(request)
        await self.socket.send_json({'op': 10, 'd': {'heartbeat_interval': INTERVAL_MS}})
        async for msg in self.socket:
            frame = msg.json()
            self.valid &= frame['op'] == 1
            if not self.suppress:
                self.arrivals.append(time.monotonic())
                self.last_sequence = frame['d']
                await self.socket.send_json({'op': 11, 'd': None})
        return self.socket

    async def receive(self, client, gateway):
        async for msg in client:
            await gateway.received_message(msg.data)
            if msg.json()['op'] == 11:
                self.acks.append(time.monotonic())

    async def check(self, gateway, receiver, last):
        # Wait for the heartbeat carrying the final dispatch sequence and its ACK.
        async with asyncio.timeout(1):
            while self.last_sequence != last or len(self.arrivals) != len(self.acks):
                await asyncio.sleep(.002)
        self.suppress = True
        require(self.valid and gateway.open and gateway.sequence == last, 'gateway sequence')
        require(len(self.acks) >= 10, 'too few heartbeat samples')
        gap = max(b-a for a, b in zip(self.arrivals, self.arrivals[1:])) * 1000
        delay = max(b-a for a, b in zip(self.arrivals, self.acks)) * 1000
        require(gap < GAP_LIMIT_MS and delay < GAP_LIMIT_MS, 'heartbeat or ACK delayed')
        print('HEARTBEAT connections 1 sent', len(self.arrivals), 'acked', len(self.acks),
              'max_gap_ms %.2f max_ack_processing_ms %.2f' % (gap, delay), flush=True)
        # No inbound frames, including ACKs. The real SDK must close this connection.
        keeper = gateway._keep_alive
        await asyncio.wait_for(receiver, timeout=3)
        await asyncio.to_thread(keeper.join, 1)
        require(not keeper.is_alive() and not gateway.open and gateway._close_code == 4000,
                'SDK did not close the silent connection')
        print('CONTROL silent peer detected, SDK close 4000', flush=True)


@asynccontextmanager
async def loopback(dispatch):
    peer = Peer()
    app = web.Application()
    app.router.add_get('/', peer.accept)
    runner = web.AppRunner(app, shutdown_timeout=1)
    await runner.setup()
    sock = socket.socket()
    try:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        await web.SockSite(runner, sock).start()
        async with ClientSession(trust_env=False) as session:
            async with session.ws_connect(f'http://127.0.0.1:{port}/') as client:
                gateway = DiscordWebSocket(client, loop=asyncio.get_running_loop())
                gateway.shard_id = 0
                gateway._max_heartbeat_timeout = .8
                gateway._discord_parsers = {'LAB_ACTION': dispatch}
                receiver = asyncio.create_task(peer.receive(client, gateway))
                try:
                    async with asyncio.timeout(2):
                        while not peer.acks:
                            if receiver.done():
                                receiver.result()
                                raise RuntimeError('no handshake')
                            await asyncio.sleep(.002)
                    yield peer, gateway, receiver
                finally:
                    if gateway._keep_alive:
                        gateway._keep_alive.stop()
                    receiver.cancel()
                    await asyncio.gather(receiver, return_exceptions=True)
    finally:
        await runner.cleanup()
        sock.close()
