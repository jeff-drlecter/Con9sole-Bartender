"""Real discord.py heartbeat and parser on one local WebSocket. No login."""
import asyncio
import socket
import time
from contextlib import asynccontextmanager

from aiohttp import ClientSession, web
from discord.gateway import DiscordWebSocket


def require(condition, reason):
    if not condition:
        raise AssertionError(reason)


INTERVAL_MS = 50
GAP_LIMIT_MS = 250


class Peer:
    def __init__(self):
        self.socket = None
        self.arrivals = []
        self.acks = []
        self.connections = 0
        self.last_sequence = None
        self.valid = True

    async def accept(self, request):
        self.connections += 1
        require(self.socket is None, 'unexpected reconnect')
        self.socket = web.WebSocketResponse()
        await self.socket.prepare(request)
        await self.socket.send_json({'op': 10, 'd': {'heartbeat_interval': INTERVAL_MS}})
        async for msg in self.socket:
            frame = msg.json()
            self.valid &= frame['op'] == 1
            self.arrivals.append(time.monotonic())
            self.last_sequence = frame['d']
            await self.socket.send_json({'op': 11, 'd': None})
        return self.socket

    async def check(self, gateway, receiver, last):
        # Wait for the heartbeat carrying the final dispatch sequence and its ACK.
        async with asyncio.timeout(1):
            while self.last_sequence != last or len(self.arrivals) != len(self.acks) or len(self.acks) < 12:
                await asyncio.sleep(.002)
        require(self.connections == 1 and not receiver.done(), 'reconnect or dead reader')
        require(self.valid and gateway.open and gateway.sequence == last, 'gateway sequence')
        gap = max(b-a for a, b in zip(self.arrivals, self.arrivals[1:])) * 1000
        delay = max(b-a for a, b in zip(self.arrivals, self.acks)) * 1000
        require(gap < GAP_LIMIT_MS and delay < GAP_LIMIT_MS, 'heartbeat or ACK delayed')
        print('HEARTBEAT connections 1 sent', len(self.arrivals), 'acked', len(self.acks),
              'max_gap_ms %.2f max_ack_processing_ms %.2f' % (gap, delay), flush=True)


@asynccontextmanager
async def loopback(bot):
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
        async with connect(bot, port, bot._connection.parse_interaction_create, peer) as connection:
            yield peer, *connection
    finally:
        await runner.cleanup()
        sock.close()


@asynccontextmanager
async def connect(bot, port, parser, peer=None):
    async with ClientSession(trust_env=False) as session:
        async with session.ws_connect(f'http://127.0.0.1:{port}/') as client:
            gateway = DiscordWebSocket(client, loop=asyncio.get_running_loop())
            gateway.shard_id = 0
            gateway._max_heartbeat_timeout = .8
            gateway._dispatch = bot.dispatch
            gateway._discord_parsers = {'INTERACTION_CREATE': parser}
            acknowledged = asyncio.Event()

            async def receive():
                async for msg in client:
                    await gateway.received_message(msg.data)
                    if msg.json()['op'] == 11:
                        if peer is not None:
                            peer.acks.append(time.monotonic())
                        acknowledged.set()

            receiver = asyncio.create_task(receive())
            try:
                async with asyncio.timeout(2):
                    while not acknowledged.is_set():
                        if receiver.done():
                            receiver.result()
                            raise RuntimeError('no handshake')
                        await asyncio.sleep(.002)
                yield gateway, receiver
            finally:
                if gateway._keep_alive:
                    gateway._keep_alive.stop()
                    await asyncio.to_thread(gateway._keep_alive.join, 1)
                receiver.cancel()
                await asyncio.gather(receiver, return_exceptions=True)
                if not receiver.cancelled():
                    receiver.result()
