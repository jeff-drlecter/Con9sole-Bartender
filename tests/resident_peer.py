"""Real discord.py heartbeat and parser on one local WebSocket. No login."""
import asyncio
import socket
import time
from contextlib import asynccontextmanager

from aiohttp import ClientSession, web
import discord
from discord.gateway import DiscordWebSocket

from features.language_preferences import ROLE_NAMES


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
        async with connect(bot, port, peer) as connection:
            yield peer, *connection
    finally:
        await runner.cleanup()
        sock.close()


@asynccontextmanager
async def connect(bot, port, peer):
    async with ClientSession(trust_env=False) as session:
        async with session.ws_connect(f'http://127.0.0.1:{port}/') as client:
            gateway = DiscordWebSocket(client, loop=asyncio.get_running_loop())
            gateway.shard_id = 0
            gateway._max_heartbeat_timeout = .8
            gateway._dispatch = bot.dispatch
            gateway._discord_parsers = {'INTERACTION_CREATE': bot._connection.parse_interaction_create}
            acknowledged = asyncio.Event()

            async def receive():
                async for msg in client:
                    await gateway.received_message(msg.data)
                    if msg.json()['op'] == 11:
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


class Responses:
    def __init__(self, actors):
        self.peer = None
        self.actor, self.other = actors
        self.sent = {}
        self.waiting = {}
        self.starts = {}
        self.durations = []
        self.submits = []
        self.duplicates = 0

    async def execute_webhook(self, *args, **kwargs):
        self.duplicates += 1
        raise AssertionError('unexpected followup')

    async def create_interaction_response(self, iid, token, *, params, **kwargs):
        if iid in self.sent:
            self.duplicates += 1
            raise AssertionError('multiple replies to the same interaction')
        require(token == f'fixture-{iid}', 'reply crossed recipients')
        payload = params.payload
        self.sent[iid] = payload
        self.durations.append((time.monotonic() - self.starts[iid]) * 1000)
        self.waiting[iid].set_result(payload)
        if payload['type'] == 4:
            self.submits.append(self.durations[-1])
        return {'interaction': {'id': str(iid), 'type': payload['type'],
                                'response_message_id': str(iid + 5000)}}

    async def send(self, kind, data, actor):
        seq = len(self.starts) + 1
        iid = 100000000000000000 + seq
        self.starts[iid] = time.monotonic()
        self.waiting[iid] = asyncio.get_running_loop().create_future()
        payload = dict(id=str(iid), type=kind, application_id='99', version=1,
                       attachment_size_limit=1024, token=f'fixture-{iid}', guild_id='1',
                       member=actor, data=data)
        await self.peer.socket.send_json(dict(op=0, t='INTERACTION_CREATE', s=seq, d=payload))
        async with asyncio.timeout(1.5):
            return await self.waiting[iid]

    async def open(self, *, other=False):
        opened = await self.send(3, dict(
            component_type=2, custom_id='bartender:quick:menu_search'), self.other if other else self.actor)
        require(opened['type'] == 9, 'expected search form')
        return opened['data']

    async def submit(self, form, query, *, other=False):
        row, = form['components']
        field = row['component'] if 'component' in row else row['components'][0]
        value = dict(type=4, custom_id=field['custom_id'], value=query)
        result = await self.send(5, dict(
            custom_id=form['custom_id'], components=[dict(type=1, components=[value])]),
            self.other if other else self.actor)
        require(result['type'] == 4, 'expected one initial message')
        body = result['data']
        require(body['flags'] & 64 and not body['allowed_mentions']['parse'], 'unsafe reply')
        buttons = tuple((b['custom_id'], b.get('label')) for row in body['components']
                        for b in row['components'])
        require(all('admin' not in key for key, label in buttons), 'admin result')
        return body['content'], buttons


def members(bot):
    roles = [dict(id='1', name='@everyone', permissions='0'),
             dict(id='2', name=ROLE_NAMES['hk'], permissions='0')]
    actors = [dict(user=dict(id=uid, username='fixture', avatar=None, discriminator='0'),
                   roles=['2'], joined_at=None, flags=0) for uid in ('100', '101')]
    state = bot._connection
    state.user = discord.ClientUser(state=state, data=dict(
        id='99', username='synthetic', avatar=None, discriminator='0', bot=True))
    state._guilds[1] = discord.Guild(state=state, data=dict(
        id='1', name='fixture', owner_id='999', roles=roles, members=actors))
    return actors
